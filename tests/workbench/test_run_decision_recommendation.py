"""Saved recommendation evidence and its complete business export stay aligned."""

import csv
import io
import json
from contextlib import nullcontext
from copy import deepcopy
from datetime import datetime
from types import SimpleNamespace

import pytest
from openpyxl import load_workbook

from core.models.duration import DAY_US, HOUR_US
from core.models.objective import OBJECTIVE_SPECS
from core.models.workbench_run_baseline import baseline_reason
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
from core.services.workbench.facts.decision_read_models import build_changeover_metrics
from core.services.workbench.facts.decision_selection_explanation import selection_explanation
from core.services.workbench.run.decision_changeovers import changeover_event_ref
from core.services.workbench.run.decision_recommendation import RecommendationSupport
from core.services.workbench.run.decision_recommendation_export import (
    COMPLETION_HEADERS,
    RECOMMENDATION_CSV_HEADERS,
    RECOMMENDATION_HEADERS,
    REMAINING_HEADERS,
    _explanations,
)
from core.services.workbench.run.decision_tradeoffs import aggregate_tradeoffs, changeover_supports, tradeoff_entry
from tests._support.changeover_scan import MACHINE, WHOLE_DAY, at, changeovers, task
from tests._support.solve_host_support import SHARED_SOLVE_HOST
from tests.workbench.batch_support import batch_route_client, post, withdraw_batch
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
                 "reference_value": 10, "selected_value": 10 + value, "reference_state": "complete", "selected_state": "complete"}
        if definition["key"] == "scheduled_setup_hours":
            delta.update(value=-2, selected_value=8, state="different_coverage", direction="neutral")
        # 两条比较链只给交付指标传共同排齐集合（已排序、无重复），其余指标传空列表。
        entries.append(tradeoff_entry(definition, delta, scope=definition["scope"],
                                      supporting_refs=remaining if definition["source"] == "runtime_operation_effort" else supports,
                                      compared_batch_refs=compared if definition["group"] == "delivery" else []))
    original = deepcopy(entries)
    result = aggregate_tradeoffs(entries, definitions)
    assert len(result["all_differences"]) == len(definitions) == 54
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
    for key, prev_num, sel_num, den, expected_diff, change in (
            ("machine_utilization_ratio", 7.8, 7.9, 8.0, 0.0125, "增加 1.3 个百分点"),  # 8 小时班多占 6 分钟：精确 1.25 个百分点
            ("machine_utilization_ratio", 7.7, 7.8, 8.0, 0.0125, "增加 1.3 个百分点"),  # 8 小时班多占 6 分钟：Fraction 消除 1.2499999999999956 尾差
            ("machine_utilization_ratio", 16.0, 16.1, 160.0, 0.000625, "增加 0.1 个百分点"),  # 160 小时多占 6 分钟：0.0625
            ("machine_utilization_ratio", 16.0, 15.95, 160.0, -0.0003125, "减少不到 0.1 个百分点"),  # 160 小时容量少占 3 分钟：0.03125
            ("machine_utilization_ratio", 4.0, 4.016, 8.0, 0.002, "增加 0.2 个百分点")):
        definition = catalog[key]
        prev_metric = {**metric_value(prev_num / den, member_unit="machine"), "numerator_hours": prev_num, "denominator_hours": den,
                       "numerator_us": round(prev_num * HOUR_US), "denominator_us": round(den * HOUR_US)}
        sel_metric = {**metric_value(sel_num / den, member_unit="machine"), "numerator_hours": sel_num, "denominator_hours": den,
                      "numerator_us": round(sel_num * HOUR_US), "denominator_us": round(den * HOUR_US)}
        delta = metric_delta(definition, sel_metric, prev_metric)
        item = tradeoff_entry(definition, delta, scope=definition["scope"], supporting_refs=[], compared_batch_refs=[])
        assert item["value"] == expected_diff and item["state"] == "comparable"
        assert item["text"] == definition["label"] + change + "。"
    for key, previous, selected, change in (
            ("machine_util_avg", 7.7 / 8, 7.8 / 8, "增加 1.2 个百分点"),  # 原始浮点差乘百是 1.2499999999999956
            ("makespan_hours", 1, 0.999, "减少不到 0.01 小时"),
            ("makespan_hours", 10, 10.125, "增加 0.13 小时"),  # 恰好半位（7 分 30 秒）向远离零进位
            ("makespan_hours", 120.25, 1354.75, "增加 1,234.5 小时")):
        definition = catalog[key]
        delta = metric_delta(definition, metric_value(selected, member_unit="machine"), metric_value(previous, member_unit="machine"))
        item = tradeoff_entry(definition, delta, scope=definition["scope"], supporting_refs=[], compared_batch_refs=[])
        assert item["value"] == selected - previous and item["state"] == "comparable"
        assert item["text"] == definition["label"] + change + "。"


def test_changeover_supports_name_only_the_events_the_other_side_does_not_share():
    """R18-A2：推荐与值班台共用的切换依据（``changeover_supports``）只看切换次数朝差值方向变化的设备：先消去两侧完全相同的
    切换（两道工序、工种与报工分段都相同），再把同一对工序与工种的其余切换一对一消去，只指向剩下的事件；次数减少时指向基准一侧。
    两侧都在设备一上做 a→b→c，所选侧 a 分两段报工，又把 d 从另一台挪到 c 之后：分段不同的 a→b 与完全相同的 b→c 都抵消，
    依据只有 c→d。设备三两侧各换型一次、只是先后对调，次数没变，不作依据。"""
    operator = {"ref": "operator:one", "label": "归档人员"}
    third = {"ref": "machine:three", "label": "第三台"}
    reference = [task("a", "T1", "车削", at("08:00:00"), at("09:00:00")),
                 task("b", "T2", "铣削", at("09:00:00"), at("10:00:00")),
                 task("c", "T1", "车削", at("10:00:00"), at("11:00:00")),
                 task("d", "T2", "铣削", at("11:00:00"), at("12:00:00"), machine={"ref": "machine:two", "label": "另一台"}),
                 task("e", "T1", "车削", at("08:00:00"), at("09:00:00"), machine=third),
                 task("f", "T2", "铣削", at("09:00:00"), at("10:00:00"), machine=third)]
    selected = [dict(reference[0], retention_reason="report_protected"), *reference[1:3], dict(reference[3], machine=MACHINE),
                dict(reference[4], start=at("09:00:00"), end=at("10:00:00")), dict(reference[5], start=at("08:00:00"), end=at("09:00:00"))]
    actual = {"row:a": ((datetime.fromisoformat(at("08:00:00")), datetime.fromisoformat(at("08:30:00")), MACHINE, operator),
                        (datetime.fromisoformat(at("08:30:00")), datetime.fromisoformat(at("09:00:00")), MACHINE, operator))}
    scans = {"reference": changeovers(reference, **WHOLE_DAY), "selected": changeovers(selected, actual, **WHOLE_DAY)}
    shown = {name: [(event["machine_ref"], event["previous_operation_ref"], event["next_operation_ref"], event["previous_segment_index"])
                    for event in scans[name]["events"]] for name in scans}
    assert shown == {
        "reference": [(MACHINE["ref"], "operation:a", "operation:b", None), ("machine:three", "operation:e", "operation:f", None),
                      (MACHINE["ref"], "operation:b", "operation:c", None)],
        "selected": [(MACHINE["ref"], "operation:a", "operation:b", 1), ("machine:three", "operation:f", "operation:e", None),
                     (MACHINE["ref"], "operation:b", "operation:c", None), (MACHINE["ref"], "operation:c", "operation:d", None)]}
    definition = next(row for row in metric_definitions() if row["key"] == "type_changeover_count")
    window = (datetime.fromisoformat(at("00:00:00")), datetime.fromisoformat("2026-09-10T00:00:00"))
    source = SimpleNamespace(
        run={"run_ref": "run"}, comparison_mode="candidates", reference_ref="reference", selected_ref="candidate",
        baseline={"state": "available"}, closed_out_operation_refs=frozenset(), resource_view="selected_batches",
        operation_refs=frozenset(row["operation_ref"] for row in reference), operation_batch_ref=lambda ref: "batch:one",
        scope={"range_start": window[0].isoformat(), "range_end": window[1].isoformat()}, window_bounds=window)
    looked_up = []

    def bounds(side, operation_refs):
        looked_up.append((side, operation_refs))
        return dict.fromkeys(operation_refs)

    for side, (before, after) in (("selected", ("reference", "selected")), ("reference", ("selected", "reference"))):
        previous, current = (build_changeover_metrics(scans[name])["type_changeover_count"] for name in (before, after))
        delta = metric_delta(definition, current, previous)
        assert (delta["state"], delta["value"]) == ("comparable", 1 if side == "selected" else -1)
        events = {"reference": scans[before]["events"], "selected": scans[after]["events"]}
        [support] = changeover_supports(source, "candidate", definition, delta, events.__getitem__, bounds)
        extra = scans["selected"]["events"][3]
        assert (support["kind"], support["side"], support["candidate_ref"]) == ("changeover", side, "candidate")
        assert support["ref"] == changeover_event_ref(side, extra)
        assert (support["drill"]["operation_ref"], support["drill"]["selected_row_ref"]) == ("operation:d", "row:d")
        assert support["drill"]["candidate_ref"] == ("candidate" if side == "selected" else "reference")
    assert looked_up == [("selected", ["operation:d"]), ("reference", ["operation:d"])]
    # 差值为 0 或不可比：不读事件也不查边界，调用方只列整页切换明细。
    for delta in ({"state": "comparable", "value": 0}, {"state": "different_coverage", "value": None}):
        assert changeover_supports(source, "candidate", definition, delta, pytest.fail, pytest.fail) == []


def test_recommendation_export_note_adds_only_the_reason_its_sentence_leaves_out():
    """R15-A6：两侧范围不同的交付差值，说明句不写具体原因（页面另列“说明 N”）：推荐导出的“说明”格把原因接在句后；
    缺少可比较数值的说明句已是“指标名：原因”，照原句不重复。两侧各自的状态随取舍条目原样交出。"""
    definitions = {row["key"]: row for row in metric_definitions()}
    delivery = {**metric_value(1, total=2, covered_refs=["b1", "b2"], member_unit="batch"), "closed_out_batch_refs": []}
    changed = tradeoff_entry(definitions["overdue_count"],
                             metric_delta(definitions["overdue_count"], delivery, delivery, delivery_comparable=False),
                             scope="common_completed_batches", supporting_refs=[], compared_batch_refs=["b1", "b2"])
    absent = baseline_reason("no_admission_baseline")
    missing = tradeoff_entry(definitions["changed_operation_count"], metric_delta(
        definitions["changed_operation_count"], metric_value(3, total=3, member_unit="operation"),
        metric_value(None, total=3, unknown=3, reason=absent, member_unit="operation")),
        scope="full_admission", supporting_refs=[], compared_batch_refs=[])
    assert (changed["state"], changed["reference_state"], changed["selected_state"]) == ("different_coverage", "complete", "complete")
    assert (missing["state"], missing["reference_state"], missing["selected_state"]) == ("unavailable", "unavailable", "complete")
    basis = {"primary_objective": "min_overdue", "target_objectives": ["min_overdue"], "selected_candidate_ref": None,
             "objective_winners": {"min_overdue": None}, "objective_winner_reasons": {"min_overdue": None},
             "objective_field_order": {"min_overdue": []}, "selected_score": [], "reason_code": None,
             "explanation": {"entries": [], "issues": []}}
    data = {"selection_basis": basis, "recommendation": {"state": "available", "recommendation_type": "partial", "headline": "synthetic",
            "current_comparison": {"benefits": [], "costs": [], "all_differences": [changed, missing]}}}
    notes = {row["指标标识"]: row["说明"] for row in _explanations(data) if row["record_kind"] == "difference"}
    assert notes == {"overdue_count": "超期批次的两侧评价范围不同，按各自范围列出。（交付依据或实绩时间不同）",
                     "changed_operation_count": "调整工序：" + absent["message"]}


def test_selection_explanation_reads_the_saved_business_selection():
    # 评分按生产口径（run/solve_candidates.card_candidate）：分量已知时每项都是数值，小时分量是微秒换算的小数；分量未知时
    # 只有未安排工序数，其余补 None。
    primary = "min_changeover"
    field_order = {target: ["failed_ops", *OBJECTIVE_SPECS[target].metric_keys]
                   for target in OBJECTIVE_SPECS[primary].target_objectives}
    basis = {"primary_objective": primary, "objective_field_order": field_order,
             "selected_score": [0, 1, 0, 0.0, 0.0, 12.5], "scoring_scope": {"is_complete": True, "components_known": True},
             "strategy_cards": None}
    candidates_by_ref = {"cand-1": {"candidate_ref": "cand-1", "strategy_role": None}}
    recorded = deepcopy(basis)
    explanation = selection_explanation(basis, candidates_by_ref)
    assert explanation["headline"] == "按“最少换型次数”推荐本次找到的最佳完整方案。"
    rows = {item["key"]: item for item in explanation["entries"]}
    assert list(rows) == ["shared_objectives", "score_failed_ops", "score_changeover_count", "score_overdue_count",
                          "score_total_tardiness_hours", "score_weighted_tardiness_hours", "score_makespan_hours"]
    assert rows["shared_objectives"]["scope"] == "shared_search"
    assert (rows["score_changeover_count"]["label"], rows["score_changeover_count"]["selected_value"],
            rows["score_changeover_count"]["unit"]) == ("算法工种切换", 1, "次")
    assert (rows["score_makespan_hours"]["state"], rows["score_makespan_hours"]["selected_value"],
            rows["score_makespan_hours"]["unit"]) == ("complete", 12.5, "小时")
    assert explanation["issues"] == [] and basis == recorded
    partial = selection_explanation(dict(basis, scoring_scope={"is_complete": False, "components_known": True}), candidates_by_ref)
    assert partial["headline"] == "在本次已安排工序和完整批次范围内，按“最少换型次数”推荐最佳方案。" and partial["issues"] == []
    unknown = selection_explanation(dict(basis, selected_score=[2, None, None, None, None, None],
                                         scoring_scope={"is_complete": False, "components_known": False}), candidates_by_ref)
    assert unknown["headline"] == "已保存算法选中的部分安排；所选范围缺少完整评分依据。"
    assert unknown["issues"] == [{"code": "score_components_unavailable", "message": "所选范围缺少完整评分分量。"}]
    unknown_scores = [(item["key"], item["state"], item["selected_value"]) for item in unknown["entries"][1:]]
    assert unknown_scores == [("score_failed_ops", "complete", 2)] + [
        ("score_" + field, "unavailable", None) for field in field_order[primary][1:]]

    # 策略卡 A 不可用、实际仅生成 B/C 两套方案时，推荐说明按实际套数写“两套”，不硬编码“三套”。
    two_cards = {
        "cand-b": {"candidate_ref": "cand-b", "strategy_role": "rush_minimal_shift", "label": "急单最小顺延"},
        "cand-c": {"candidate_ref": "cand-c", "strategy_role": "global_reoptimize", "label": "整盘重优"},
    }
    two_basis = {
        **basis,
        "selected_candidate_ref": "cand-b",
        "objective_winners": {target: "cand-b" for target in OBJECTIVE_SPECS[primary].target_objectives},
        "strategy_cards": {
            "insert_only": {"available": False, "reason": "原计划冲突"},
            "rush_minimal_shift": {"available": True},
            "global_reoptimize": {"reused_from_role": None, "reused_label": None},
            "primary_winner_relation": "same_candidate",
        },
    }
    two_exp = selection_explanation(two_basis, two_cards)
    assert "两套" in two_exp["headline"] and "三套" not in two_exp["headline"]
    assert "本轮生成两套候选方案" in two_exp["entries"][0]["text"]
    assert (two_exp["entries"][1]["key"], two_exp["entries"][1]["label"]) == (
        "primary_objective_winner", "主目标（最少换型次数）方向代表")


def test_operation_supports_keep_known_changes_and_removed_reference_arrangements(candidate_case, monkeypatch):
    """调整工序的支撑证据与调整计数读同一份保存比较：正式计划之后新增的工序、正式计划里有而候选因缺料未排的工序与换设备
    工序各指向持有安排的一侧；两侧都没有安排的工序不算调整。"""
    from datetime import date

    from core.infrastructure.transaction import TransactionManager
    from core.models.workbench_batch_material import normalize_material_changes
    from core.services.workbench.batch.facts import BatchFacts
    from core.services.workbench.batch.materials import WorkbenchBatchMaterialService
    from core.services.workbench.batch.scope import BatchFactScope
    from core.services.workbench.facts.candidate_store import CandidateStore
    from core.services.workbench.run.decision import operation_change_metrics_from_sql
    from core.services.workbench.run.decision_source import DecisionSource, admit_decision_query
    from core.services.workbench.run.worker import WorkbenchRunWorker
    from tests.workbench.run_candidate_adoption_support import INTENT, preview, service
    from tests.workbench.run_decision_support import add_pair, operator_shift

    case = candidate_case
    add_pair(case)
    # 首版采用前定好结构：第一道工序不指定设备与人员、交自动派工，第二道工序固定在 M1/O1；O2 在 9 日休假，首版第一道
    # 工序只能派到 M1/O1。
    case.conn.execute("UPDATE BatchOperations SET machine_id=NULL, operator_id=NULL WHERE id=?", (case.op_id,))
    removed_id = case.operation(seq=2)
    case.config(auto_assign_enabled="yes")
    operator_shift(case, "O2", "2026-09-09", "08:00", "16:00", allow="no")
    case.conn.commit()
    accepted = case.accept(key="decision-support-run-000001")
    first = WorkbenchRunWorker(case.conn, clock=datetime.now, solve_host=SHARED_SOLVE_HOST).execute(accepted["run_ref"], admit_claim=nullcontext(True))["candidates"][0]["candidate_ref"]
    plan = service(case.conn).adopt(first, preview(case, first), "decision-support-adoption-01", INTENT)["data"]["official_plan"]
    # 采用后第二道工序登记缺料的物料需求：分段齐套时这次排产不排它；B2 是正式计划之后新加的批次；O2 9 日回来上班、
    # O1 当天休假，第一道工序由自动派工改派到 M2/O2。
    case.conn.execute("INSERT INTO Materials(material_id,name,unit) VALUES ('STEEL','钢材','件')")
    case.conn.commit()
    b1_ref = case.ref("batch", "B1")
    with TransactionManager(case.conn).transaction():
        scope = BatchFactScope(BatchFacts(case.conn, material_day=date.today().isoformat()), command=True,
                               mode="single_instance", target_ref=b1_ref)
        registered = WorkbenchBatchMaterialService(case.conn).apply_normalized(scope, b1_ref, normalize_material_changes({
            "removed_keys": [], "rows": [{"row_key": None, "material_ref": case.ref("material", "STEEL"),
                                          "required_quantity": 3, "available_quantity": 0,
                                          "operation_ref": operation_ref(case, removed_id), "arrivals": []}]}))
    assert registered.result == "committed", registered
    case.batch("B2")
    added_id = case.operation("B2")
    operator_shift(case, "O2", "2026-09-09", "08:00", "16:00")
    operator_shift(case, "O1", "2026-09-09", "08:00", "16:00", allow="no")
    case.conn.commit()
    accepted = case.accept(key="decision-support-run-000002", settings=case.settings("B1", "B2", material_strategy="stage"))
    finished = WorkbenchRunWorker(case.conn, clock=datetime.now, solve_host=SHARED_SOLVE_HOST).execute(
        accepted["run_ref"], admit_claim=nullcontext(True))
    run_ref, refs = finished["run_ref"], [row["candidate_ref"] for row in finished["candidates"]]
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
        # 前提：第一道工序在正式计划里是 M1/O1，推荐方案改派到 M2/O2；缺料的第二道工序推荐方案未排。
        assert [(row["machine"]["ref"], row["operator"]["ref"]) for row in (
            source.operation_arrangements(side)[machine_changed] for side in ("reference", selected))] == [
            (case.ref("machine", "M1"), case.ref("operator", "O1")), (case.ref("machine", "M2"), case.ref("operator", "O2"))]
        assert removed not in source.operation_arrangements(selected)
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
        source.materialize_changeovers(selected)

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
    # 换型扫描是内核调用：快照里只登记，关快照后再投影。
    assert source.changeovers.events(selected) == []
    event_definition = next(row for row in metric_definitions() if row["key"] == "type_changeover_count")
    zero_events = supports.entries(event_definition, {"value": 0, "state": "comparable", "direction": "equal"})
    assert len(zero_events) == 1 and zero_events[0]["kind"] == "collection"
    assert zero_events[0]["drill"]["comparison_tab"] == "changeovers" and zero_events[0]["drill"]["detail_query"] == {}

    basis = {"primary_objective": "min_changeover", "target_objectives": ["min_changeover"],
             "selected_candidate_ref": selected, "objective_winners": {"min_changeover": selected},
             "objective_winner_reasons": {"min_changeover": None}, "objective_field_order": {"min_changeover": []},
             "selected_score": [], "reason_code": "primary_objective_best_found",
             "scoring_scope": None, "evidence_state": "complete", "explanation": {"entries": [], "issues": []}}
    entry = tradeoff_entry(definition, {"value": None, "reference_value": None, "selected_value": None,
                                        "state": "unavailable", "direction": "neutral",
                                        "reference_state": "unavailable", "selected_state": "unavailable"},
                           scope=definition["scope"], supporting_refs=changed, compared_batch_refs=[])
    data = {"selection_basis": basis, "recommendation": {"state": "available", "recommendation_type": "partial", "headline": "synthetic",
            "current_comparison": {"benefits": [], "costs": [], "all_differences": [entry]}}}
    removed_export = [row for row in _explanations(data) if row["record_kind"] == "support" and row["相关明细永久编号"] == removed]
    assert removed_export and all(row["相关明细候选编号"] == selected for row in removed_export)
    filters = {row["相关明细筛选字段"]: row["相关明细筛选值"] for row in removed_export}
    assert filters["side"] == "reference" and filters["reference_view"] is True and filters["plan_ref"] == plan["plan_ref"]


def test_batch_supports_open_the_batch_among_every_delivery_state(candidate_case):
    """R17-A2：采用后 B1 工时从 2 小时改为 10 小时，再排时越过 9 日交期。推荐与值班台的超期依据同一构造：打开批次明细里的
    B1，交付筛选放开为全部，批次身份同时写在目标顶层。人员指标的集合依据按人员打开资源明细。"""
    from core.models.workbench_run_candidate import RunCandidateReadScope
    from core.services.workbench.run.candidate_comparison import read_candidate_comparison
    from core.services.workbench.run.worker import WorkbenchRunWorker
    from tests.workbench.run_candidate_adoption_support import INTENT, preview, service
    from tests.workbench.run_decision_support import FIRST_READ

    case = candidate_case
    case.conn.execute("UPDATE Batches SET quantity=1, due_date='2026-09-09' WHERE batch_id='B1'")
    refs = []
    for number, unit_us in ((1, 2 * HOUR_US), (2, 10 * HOUR_US)):
        case.conn.execute("UPDATE BatchOperations SET unit_us=? WHERE id=?", (unit_us, case.op_id))
        case.conn.commit()
        accepted = case.accept(key="rec-batch-support-run-" + str(number))
        result = WorkbenchRunWorker(case.conn, clock=datetime.now, solve_host=SHARED_SOLVE_HOST).execute(accepted["run_ref"], admit_claim=nullcontext(True))
        refs.append(result["candidates"][0]["candidate_ref"])
        if number == 1:
            service(case.conn).adopt(refs[0], preview(case, refs[0]), "rec-batch-support-adoption", INTENT)
    window = {"range_start": "2026-09-09T00:00:00", "range_end": "2026-09-26T00:00:00"}
    client = api(case)
    recommended = {row["metric_key"]: row for row in decision_summary(
        client, result["run_ref"], comparison_mode="admission_official", selected_candidate_ref=refs[1], **window,
    )["data"]["recommendation"]["current_comparison"]["all_differences"]}
    dashboard, _ = read_candidate_comparison(case.conn, RunCandidateReadScope(refs[1], **window), **FIRST_READ)
    shown = {row["metric_key"]: row for row in dashboard["tradeoffs"]["all_differences"]}
    b1 = case.ref("batch", "B1")
    for name in ("overdue_count", "total_tardiness_hours"):
        assert recommended[name]["direction"] == "worse"
        [support] = recommended[name]["supporting_refs"]
        assert (support["kind"], support["ref"], support["side"], support["drill"]["batch_ref"]) == ("batch", b1, "selected", b1)
        assert (support["drill"]["comparison_tab"], support["drill"]["detail_query"]) == ("batches", {"batch_ref": b1, "delivery_filter": "all"})
        assert shown[name]["supporting_refs"] == recommended[name]["supporting_refs"]
    # 只有一名人员：加权占用分布差异两侧都是 0，差值没有单资源可拆，挂人员集合。
    assert (recommended["operator_balance_cv"]["state"], recommended["operator_balance_cv"]["value"]) == ("comparable", 0)
    [collection] = recommended["operator_balance_cv"]["supporting_refs"]
    assert (collection["kind"], collection["drill"]["comparison_tab"]) == ("collection", "resources")
    assert collection["drill"]["detail_query"] == {"resource_kind": "operator"}
    assert shown["operator_balance_cv"]["supporting_refs"] == recommended["operator_balance_cv"]["supporting_refs"]


def test_unspecified_due_is_excluded_from_common_completed_delivery(candidate_case):
    case = candidate_case
    case.conn.execute("UPDATE Batches SET due_date='9999-12-31' WHERE batch_id='B1'")
    case.conn.commit()
    run_ref, refs = compute(case)
    client = api(case)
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
    case.conn.execute("UPDATE BatchOperations SET setup_us=7200000000,unit_us=10800000000 WHERE id=?", (case.op_id,))
    operation_ids = {"B1": case.op_id}
    for number in range(2, 7):
        case.batch("B" + str(number), quantity=1, due_date="2026-09-10")
        operation_ids["B" + str(number)] = case.operation("B" + str(number), setup_us=3 * HOUR_US, unit_us=3 * HOUR_US)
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
    client = api(case)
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
    assert len(differences) == 54
    definitions = {entry["key"]: entry for entry in data["metric_definitions"]}
    for entry in recommendation["current_comparison"]["all_differences"]:
        exported = differences[entry["metric_key"]]
        assert entry["metric_version"] == definitions[entry["metric_key"]]["metric_version"]
        assert exported["指标版本"] == entry["metric_version"]
        assert exported["范围"] == METRIC_SCOPE_LABELS[entry["scope"]] and exported["来源"] == METRIC_SOURCE_LABELS[entry["source"]]
        assert exported["状态"] == RECOMMENDATION_STATE_LABELS[entry["state"]]
        # 两侧都不适用写“本范围不适用”，其余没有差值写“完整差值待确认”，有数（含 0）才写方向词表的中文。
        assert exported["变化方向"] == (RECOMMENDATION_STATE_LABELS["not_applicable"] if entry["state"] == "not_applicable" else "完整差值待确认" if entry["value"] is None else DECISION_DIRECTION_LABELS[entry["direction"]])
        # 说明句没写出的原因（不是“指标名：原因”，页面另列为“说明 N”）接在句后括号里；句子已写出原因的照原句。
        reason = entry["reason"]
        appended = reason is not None and entry["text"] != entry["label"] + "：" + reason["message"]
        assert exported["说明"] == (entry["text"] + "（" + reason["message"] + "）" if appended else entry["text"])
        for field, key in (("基准值", "reference_value"), ("比较对象值", "selected_value"), ("差值", "value")):
            if entry[key] is None:
                assert exported[field] == ""
            elif entry["unit"] == "%":
                # 比例写成百分点：乘 100 后按十位小数取整，二进制浮点尾巴不进文件。
                assert float(exported[field]) == round(entry[key] * 100, 10)
            else:
                assert float(exported[field]) == entry[key]
    # 两份候选的计算用时都不适用：说明写具体原因（共同优化计时），不只写“不适用”。
    shared_run_time = "计算用时：计算用时属于本轮共同优化。"
    assert differences["elapsed_seconds"]["说明"] == shared_run_time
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
                if key == "elapsed_seconds":
                    assert values[index["说明"]].value == shared_run_time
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
    process_sheets = ["共同计算", "目标预算", "进步事件", "搜索阶段", "评价范围", "范围成员"]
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


def _changeover_collection(item):
    """切换差值为零或不可比：依据只是整页切换明细，不读事件。"""
    [support] = item["supporting_refs"]
    assert (support["kind"], support["ref"], support["side"]) == ("collection", None, "selected")
    assert (support["drill"]["comparison_tab"], support["drill"]["detail_query"]) == ("changeovers", {})
    return support


def _event_drill(item):
    """切换明细页同一事件后一道工序的甘特定位，去掉明细页自带的返回页签，就是依据该有的定位。"""
    return {key: value for key, value in item["drill"]["next"].items() if key != "comparison_tab"}


def test_recommendation_changeover_supports_locate_exact_gantt_segment_and_export_index(candidate_case, monkeypatch):
    """R18-A2：正式计划把 B1 第 1 道（车）放 M1、B2 第 1 道与 B1 第 2 道（都精车）放 M2，没有切换；两道第 1 道都分两段在 M1、M2
    报实绩后再排，推荐方案在两台设备各多一次切换（分段 0、1）。推荐依据不读安排明细，直达这两段后一道工序的甘特位置，与切换
    明细页同一事件的定位逐字段相同，导出带齐分段序号；有切换设备数按设备打开切换明细的所选侧。值班台同一比较给出同样两条依据。
    以推荐方案自身为基准，两项差值都是 0，依据都只是整页切换明细。"""
    from core.services.workbench.run.decision_source import DecisionSource
    from core.services.workbench.run.worker import WorkbenchRunWorker
    from tests.workbench.dashboard_support import api as dashboard_api
    from tests.workbench.run_candidate_adoption_support import INTENT, preview, service
    from tests.workbench.run_decision_support import add_pair

    case = candidate_case
    day = "2026-09-09"
    add_pair(case)
    case.conn.execute("INSERT INTO OpTypes(op_type_id,name) VALUES ('T2','精车')")
    for machine_id in ("M1", "M2"):
        case.conn.execute("INSERT INTO MachineOpTypes(machine_id,op_type_id) VALUES (?,'T2')", (machine_id,))
    case.batch("B2", quantity=3)
    # 精车的两道工序派在 M2/O2，B1 第 1 道在 M1/O1：正式计划里两台设备各自只做一种工种。
    op_b2 = case.operation("B2", seq=1, op_type_id="T2", op_type_name="精车", setup_us=0, unit_us=HOUR_US,
                           machine_id="M2", operator_id="O2")
    # B1 第 2 道（精车，未报工）让下一轮仍有可排工序。
    op_finish = case.operation("B1", seq=2, op_type_id="T2", op_type_name="精车", machine_id="M2", operator_id="O2")
    case.conn.commit()

    _, first_refs = compute(case, case.settings("B1", "B2", start_date=day))
    version = service(case.conn).adopt(first_refs[0], preview(case, first_refs[0]), "rec-changeover-seg-adopt-1",
                                       INTENT)["data"]["official_plan"]["version"]
    assert {row[0]: row[1] for row in case.conn.execute("SELECT op_id, machine_id FROM Schedule WHERE version=?", (version,))} == {
        case.op_id: "M1", op_b2: "M2", op_finish: "M2"}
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
    second_result = WorkbenchRunWorker(case.conn, clock=datetime.now, solve_host=SHARED_SOLVE_HOST).execute(
        second_accepted["run_ref"], admit_claim=nullcontext(True))
    assert second_result is not None and second_result["state"] == "complete", second_result
    run_ref = second_result["run_ref"]
    selected_ref = second_result["candidates"][0]["candidate_ref"]
    client = api(case)
    names = ("type_changeover_count", "changed_machine_count")

    # 以推荐方案自身为基准：两侧事件相同，差值为 0，不定位具体切换。
    own = decision_summary(client, run_ref, selected_candidate_ref=selected_ref, reference_candidate_ref=selected_ref)["data"]
    diffs = {item["metric_key"]: item for item in own["recommendation"]["current_comparison"]["all_differences"]}
    for name in names:
        assert (diffs[name]["state"], diffs[name]["value"], diffs[name]["selected_value"]) == ("comparable", 0, 2)
        assert _changeover_collection(diffs[name])["drill"]["candidate_ref"] == selected_ref

    # 对比正式计划：切换依据只读保存的事件与工序边界，不解码安排明细。
    official = {"selected_candidate_ref": selected_ref, "comparison_mode": "admission_official"}
    reads, orig_arr, orig_intervals = [], DecisionSource.operation_arrangements, DecisionSource.task_intervals
    with monkeypatch.context() as patch:
        patch.setattr(DecisionSource, "operation_arrangements", lambda self, key: (reads.append(key), orig_arr(self, key))[1])
        patch.setattr(DecisionSource, "task_intervals", lambda self, key: (reads.append(key), orig_intervals(self, key))[1])
        summary_doc = decision_summary(client, run_ref, **official)
    assert reads == []
    data, snapshot = summary_doc["data"], summary_doc["meta"]["snapshot_ref"]
    recommended = data["recommendation"]["candidate_ref"]
    assert recommended == selected_ref
    diffs = {item["metric_key"]: item for item in data["recommendation"]["current_comparison"]["all_differences"]}
    for name in names:
        assert (diffs[name]["state"], diffs[name]["reference_value"], diffs[name]["selected_value"]) == ("comparable", 0, 2)
    supports = diffs["type_changeover_count"]["supporting_refs"]
    events = detail(client, run_ref, "changeovers", event_side="selected", **official)["data"]["items"]
    assert [item["ref"] for item in supports] == [item["event_ref"] for item in events]
    next_op_ref, [next_row_ref] = operation_ref(case, op_b2), {item["next_row_ref"] for item in events}
    for support, event, (machine, segment) in zip(supports, events, ((m1, 0), (m2, 1))):
        drill = support["drill"]
        assert (support["kind"], support["side"], support["candidate_ref"]) == ("changeover", "selected", recommended)
        assert drill == _event_drill(event)
        assert not {"comparison_tab", "detail_query", "selected_candidate_ref"} & set(drill)
        assert (drill["candidate_ref"], drill["resource_kind"], drill["resource_ref"]) == (recommended, "machine", machine)
        assert (drill["operation_ref"], drill["selected_row_ref"], drill["selected_segment_index"]) == (next_op_ref, next_row_ref, segment)
        assert support["ref"].startswith(f"selected:{machine}:") and support["ref"].endswith(f":{next_row_ref}:{segment}")
    # 有切换设备数：只在所选侧切换的两台设备，各自打开切换明细里这台设备的所选侧事件。
    machine_supports = diffs["changed_machine_count"]["supporting_refs"]
    assert [item["ref"] for item in machine_supports] == sorted((m1, m2))
    for support in machine_supports:
        drill = support["drill"]
        assert (support["kind"], support["side"], support["candidate_ref"]) == ("resource", "selected", recommended)
        assert (drill["candidate_ref"], drill["selected_candidate_ref"], drill["comparison_tab"]) == (recommended, recommended, "changeovers")
        assert drill["detail_query"] == {"machine_ref": support["ref"], "event_side": "selected"}
        shown = detail(client, run_ref, "changeovers", **official, **drill["detail_query"])["data"]["items"]
        assert [item["event_ref"] for item in shown] == [event["event_ref"] for event in events
                                                         if event["machine_ref"] == support["ref"]]

    csv_response = client.get(BASE + "/runs/" + run_ref + "/decision/export",
                              query_string={**official, "snapshot_ref": snapshot, "section": "recommendation", "format": "csv"})
    assert csv_response.status_code == 200, csv_response.get_data(as_text=True)
    rows = [row for row in csv.DictReader(io.StringIO(csv_response.data.decode("utf-8-sig"))) if row["record_kind"] == "support"]
    seg_rows = [row for row in rows if row["指标标识"] == "type_changeover_count" and row["相关明细筛选字段"] == "selected_segment_index"]
    assert {(row["相关明细永久编号"], row["相关明细筛选值"]) for row in seg_rows} == {
        (item["ref"], str(item["drill"]["selected_segment_index"])) for item in supports}
    assert {row["相关明细页签"] for row in rows if row["指标标识"] == "type_changeover_count"} == {"gantt"}
    machine_rows = [row for row in rows if row["指标标识"] == "changed_machine_count"]
    assert {(row["相关明细永久编号"], row["相关明细页签"], row["相关明细筛选字段"], row["相关明细筛选值"]) for row in machine_rows} == {
        (ref, "changeovers", field, value) for ref in (m1, m2)
        for field, value in (("side", "selected"), ("machine_ref", ref), ("event_side", "selected"))}

    # 值班台按同一规则、同一比较窗给出同样两条依据。
    dashboard = dashboard_api(case).get("/api/workbench/v1/dashboard/candidates/" + selected_ref + "/comparison")
    assert dashboard.status_code == 200, dashboard.get_json()
    entry = next(item for item in dashboard.get_json()["data"]["tradeoffs"]["all_differences"]
                 if item["metric_key"] == "type_changeover_count")
    assert (entry["state"], entry["value"]) == ("comparable", 2)
    assert entry["supporting_refs"] == supports


def test_recommendation_stability_supports_skip_arrangements_and_changeover_details_keep_point_and_predecessor_drills(
    candidate_case, monkeypatch
):
    """稳定性证据在默认决策摘要上零调用 operation_arrangements / task_intervals，逐字段与全量安排
    钻取一致；两侧切换次数相同，切换依据只给整页明细。保留点事件 +1us 边界与换型明细页范围外前序工序钻取。"""
    from datetime import timedelta

    from core.services.workbench.facts.candidate_store import CandidateStore
    from core.services.workbench.facts.decision_read_models import task_bounds as resolve_task_bounds
    from core.services.workbench.run.decision_impact import drill_target
    from core.services.workbench.run.decision_source import DecisionSource, admit_decision_query
    from core.services.workbench.run.worker import WorkbenchRunWorker
    from tests.workbench.run_candidate_adoption_support import INTENT, preview, service
    from tests.workbench.run_decision_support import operator_shift
    case = candidate_case
    case.conn.execute("INSERT INTO OpTypes(op_type_id,name) VALUES ('T2','Drilling')")
    case.conn.execute("INSERT INTO Machines(machine_id,name) VALUES ('M2','设备M2')")
    case.conn.execute("INSERT INTO Operators(operator_id,name) VALUES ('O2','人员O2')")
    case.conn.execute("INSERT INTO OperatorMachine(operator_id,machine_id) VALUES ('O2','M2')")
    case.conn.execute("INSERT INTO MachineOpTypes(machine_id,op_type_id) VALUES ('M1','T2')")
    case.conn.execute("INSERT INTO MachineOpTypes(machine_id,op_type_id) VALUES ('M2','T1')")
    case.conn.execute("INSERT INTO MachineOpTypes(machine_id,op_type_id) VALUES ('M2','T2')")
    case.conn.execute("UPDATE Batches SET quantity=1, due_date='2026-09-09' WHERE batch_id='B1'")
    case.conn.execute("UPDATE BatchOperations SET machine_id='M1', operator_id='O1', unit_us=3600000000 WHERE id=?", (case.op_id,))
    # 首版采用前定好全部结构。B1（T1）固定先排在 M1 作为正式计划的范围外前序；B2 只有 3 道工序（确保全量落在 LIMIT 3 内）：
    # seq=1（T2 固定 M1/O1，正式计划里跟在 B1 后形成范围外前序换型）、
    # seq=2（T1 交自动派工：O1 在 9 日只上 08:00–10:00，首版只能派到 M2/O2；第二轮 M2 不再做车削，改派到 M1/O1，同时触发
    # 换设备与候选侧换型）、
    # seq=3（零时长点事件，固定 M2/O2，紧跟第 2 道完工：首版在 9 日 11:00，第二轮随第 2 道推迟到 10 日）。
    case.batch("B2", quantity=1, due_date="2026-09-10")
    op_first = case.operation("B2", seq=1, op_type_id="T2", op_type_name="Drilling", unit_us=HOUR_US, machine_id="M1", operator_id="O1")
    op_changeover = case.operation("B2", seq=2, op_type_id="T1", op_type_name="Turning", unit_us=HOUR_US,
                                   machine_id=None, operator_id=None)
    op_point = case.operation("B2", seq=3, op_type_id="T2", op_type_name="Drilling", setup_us=0, unit_us=0,
                              machine_id="M2", operator_id="O2")
    case.config(dispatch_mode="batch_order", sort_strategy="due_date_first", auto_assign_enabled="yes")
    operator_shift(case, "O1", "2026-09-09", "08:00", "10:00")
    case.conn.commit()

    # 先采用一版正式计划（M1：B1 -> B2.op_first；M2：B2.op_changeover -> B2.op_point）。
    first_accepted = case.accept(key="rec-zero-decode-v1", settings=case.settings("B1", "B2", start_date="2026-09-09"))
    first_result = WorkbenchRunWorker(case.conn, clock=datetime.now, solve_host=SHARED_SOLVE_HOST).execute(
        first_accepted["run_ref"], admit_claim=nullcontext(True))
    assert first_result is not None and first_result["state"] == "complete"
    v1_ref = first_result["candidates"][0]["candidate_ref"]
    service(case.conn).adopt(v1_ref, preview(case, v1_ref), "rec-zero-decode-adopt-v1", INTENT)

    # 采用后经正规撤出命令撤出 B1，再取消 M2 的车削能力；第二轮排产只选 B2（总计 3 道工序），不改任何工序。
    withdraw_batch(case.conn, "B1")
    case.conn.execute("DELETE FROM MachineOpTypes WHERE machine_id='M2' AND op_type_id='T1'")
    case.conn.commit()
    accepted = case.accept(key="rec-zero-decode-run-2", settings=case.settings("B2", start_date="2026-09-09"))
    run_ref = WorkbenchRunWorker(case.conn, clock=datetime.now, solve_host=SHARED_SOLVE_HOST).execute(
        accepted["run_ref"], admit_claim=nullcontext(True))["run_ref"]
    # 推荐依据都出自本轮推荐的方案。
    selected = json.loads(case.conn.execute(
        "SELECT result_json FROM WorkbenchRunReceipts WHERE run_ref=?", (run_ref,)).fetchone()[0])["selection"][
        "selected_candidate_ref"]
    point_op_ref = operation_ref(case, op_point)
    changeover_op_ref = operation_ref(case, op_changeover)

    # 默认决策摘要全程零调用 operation_arrangements / task_intervals。
    client = api(case)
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

    diffs = {item["metric_key"]: item for item in summary_doc["data"]["recommendation"]["current_comparison"]["all_differences"]}
    stability_supports = diffs["changed_operation_count"]["supporting_refs"]
    machine_supports = diffs["machine_change_count"]["supporting_refs"]
    assert {point_op_ref, changeover_op_ref} <= {item["ref"] for item in stability_supports}
    assert [item["ref"] for item in machine_supports] == [changeover_op_ref]
    # 正式计划在 M1 上 B1 后接 B2 第 1 道、推荐方案在 M1 上 B2 第 1 道后接第 2 道，各切换一次：差值为 0，不指向任何一侧的事件。
    for name in ("type_changeover_count", "changed_machine_count"):
        assert (diffs[name]["state"], diffs[name]["reference_value"], diffs[name]["selected_value"]) == ("comparable", 1, 1)
        _changeover_collection(diffs[name])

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
        # 前提：换设备那道正式计划在 M2、推荐方案在 M1；点事件两侧都在 M2，推荐方案里随第 2 道推迟。
        m1_ref, m2_ref = case.ref("machine", "M1"), case.ref("machine", "M2")
        assert [arr[changeover_op_ref]["machine"]["ref"] for arr in (ref_arr, sel_arr)] == [m2_ref, m1_ref]
        assert [arr[point_op_ref]["machine"]["ref"] for arr in (ref_arr, sel_arr)] == [m2_ref, m2_ref]
        assert ref_intervals[ref_arr[point_op_ref]["row_ref"]][0] < sel_intervals[sel_arr[point_op_ref]["row_ref"]][0]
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
        for key in ("reference", selected):
            source.materialize_changeovers(key)

    # 换型明细页：所选侧与正式侧均能准确钻取前序与后序工序，正式侧范围外前序（B1）自动切到 full_candidate。
    # 换型扫描是内核调用：快照里只登记两侧，关快照后再投影。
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
    case.conn.execute("UPDATE BatchOperations SET unit_us=9000000000 WHERE id=?", (case.op_id,))
    case.conn.execute("INSERT INTO OpTypes(op_type_id,name,category) VALUES ('EXT','Heat treatment','external')")
    case.conn.execute("INSERT INTO Suppliers(supplier_id,name) VALUES ('S1','Supplier')")
    case.conn.execute("INSERT INTO WorkbenchSupplierOpTypes(supplier_id,op_type_id) VALUES ('S1','EXT')")
    insert_row(case.conn, "ExternalGroups", dict(group_id="EG", part_no="P1", start_seq=2, end_seq=3,
               merge_mode="merged", total_us=DAY_US, supplier_id="S1"))
    insert_row(case.conn, "ExternalGroups", dict(group_id="EG2", part_no="P1", start_seq=4, end_seq=4,
               merge_mode="separate", supplier_id="S1"))
    external = {}
    for seq, group, cycle in ((2, "EG", None), (3, "EG", None), (4, "EG2", DAY_US)):
        insert_row(case.conn, "PartOperations", dict(part_no="P1", seq=seq, op_type_id="EXT", op_type_name="Heat treatment",
                   source="external", supplier_id="S1", ext_group_id=group, ext_us=cycle, setup_us=None, unit_us=None,
                   status="active"))
        external[seq] = case.operation(seq=seq, op_type_id="EXT", op_type_name="Heat treatment", source="external",
                                       supplier_id="S1", machine_id=None, operator_id=None, setup_us=None, unit_us=None,
                                       ext_us=cycle)
    case.conn.commit()
    run_ref, refs = compute(case, case.settings(end_date="2026-09-09"))
    client = api(case)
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


def test_recommendation_changeover_decrease_points_at_the_reference_candidate(candidate_case):
    """R18-A2：主目标是“切换更少”时推荐 M1 上少切换一次的方案（compute_two_objectives）。以另一份方案为基准，切换次数差值为
    -1，依据落在基准一侧：基准方案的两次切换推荐方案都没有，甘特定位打开基准方案本身，与切换明细页基准侧同一事件逐字段相同。
    两份方案都只在 M1 上切换，有切换设备数差值为 0，只给整页切换明细。"""
    from tests.workbench.run_candidate_support import compute_two_objectives

    case = candidate_case
    case.config(objective="min_changeover")
    run_ref, refs = compute_two_objectives(case)
    client = api(case)
    recommended = decision_summary(client, run_ref)["data"]["recommendation"]["candidate_ref"]
    [reference_ref] = [ref for ref in refs if ref != recommended]
    query = {"selected_candidate_ref": recommended, "reference_candidate_ref": reference_ref}
    diffs = {item["metric_key"]: item for item in
             decision_summary(client, run_ref, **query)["data"]["recommendation"]["current_comparison"]["all_differences"]}
    entry = diffs["type_changeover_count"]
    assert (entry["state"], entry["value"], entry["reference_value"], entry["selected_value"]) == ("comparable", -1, 2, 1)
    events = detail(client, run_ref, "changeovers", **query)["data"]["items"]
    pairs = {side: {(event["previous_operation_ref"], event["next_operation_ref"]) for event in events if event["event_side"] == side}
             for side in ("reference", "selected")}
    assert len(pairs["reference"]) == 2 and not pairs["reference"] & pairs["selected"]
    removed = [event for event in events if event["event_side"] == "reference"]
    assert [support["ref"] for support in entry["supporting_refs"]] == [event["event_ref"] for event in removed]
    for support, event in zip(entry["supporting_refs"], removed):
        assert (support["kind"], support["side"], support["candidate_ref"]) == ("changeover", "reference", recommended)
        assert support["drill"] == _event_drill(event) and support["drill"]["candidate_ref"] == reference_ref
    machines = diffs["changed_machine_count"]
    assert (machines["state"], machines["value"], machines["selected_value"]) == ("comparable", 0, 1)
    assert _changeover_collection(machines)["drill"]["reference_candidate_ref"] == reference_ref


def test_r3_b2_recommendation_support_batches_reads_only_common_completed_batches(candidate_case, monkeypatch):
    """R3-B2 + C4-3：受理 2 批、共同排齐 1 批时，RecommendationSupport.batches 仅按共同排齐批次查 impact
    且 0 次读取两侧交付行，绝不扫描全量 impacts；无共同排齐批次真实方向 neutral 时 0 次查库；
    默认窗推荐候选与自身比较（资源零差值）时 window_row / 资源窗口批量测量 0 次。"""
    from core.services.workbench.facts.candidate_store import CandidateStore
    from core.services.workbench.run.decision_source import DecisionSource, admit_decision_query
    from core.services.workbench.run.worker import WorkbenchRunWorker
    from tests.workbench.run_candidate_adoption_support import INTENT
    from tests.workbench.run_candidate_adoption_support import service as adoption_service

    def _run_key(key, settings):
        accepted = case.accept(key=key, settings=settings)
        finished = WorkbenchRunWorker(case.conn, clock=datetime.now, solve_host=SHARED_SOLVE_HOST).execute(
            accepted["run_ref"], admit_claim=nullcontext(True)
        )
        assert finished is not None and finished["state"] in ("complete", "partial"), finished
        return finished["run_ref"], [row["candidate_ref"] for row in finished["candidates"]]

    case = candidate_case
    case.conn.execute("UPDATE Batches SET due_date='2026-09-09' WHERE batch_id='B1'")
    case.batch("B2", due_date="2026-09-09")
    b2_op = case.operation("B2", seq=1, setup_us=HOUR_US, unit_us=0)
    case.conn.commit()
    v1_run_ref, v1_refs = _run_key("r3-b2-rec-base-run-01", case.settings("B1", "B2"))
    adopter = adoption_service(case.conn)
    checked = adopter.preview(v1_refs[0])
    assert checked["validation"]["can_adopt"], checked
    adopted = adopter.adopt(v1_refs[0], checked["write_context"]["write_token"], "r3-b2-rec-adopt-official-v1", INTENT)
    assert adopted["result"] == "committed", adopted

    # 正式计划里的批次结构冻结，先撤出 B2 再改工时：B2 工时超出窗口导致新排产中 B2 未排齐，同时次日起排令 B1 完工推迟、
    # 拖期恶化，使共同排齐集仅为 {B1}。
    withdraw_batch(case.conn, "B2")
    response = post(batch_route_client(case.conn), "operation_update",
                    {"operation_ref": operation_ref(case, b2_op), "fields": {"setup_hours": 100}},
                    key="r3-b2-rec-hours-000001", ref=case.ref("batch", "B2"))
    assert response.status_code == 200 and response.get_json()["result"] == "committed", response.get_json()
    run_ref, refs = _run_key("r3-b2-rec-cmp-run-02", case.settings("B1", "B2", start_date="2026-09-11"))
    selected = refs[0]
    b1_ref, b2_ref = case.ref("batch", "B1"), case.ref("batch", "B2")

    store = CandidateStore(case.conn)
    with store.snapshot():
        source = DecisionSource(
            store,
            run_ref,
            admitted_query=admit_decision_query(comparison_mode="admission_official", selected_candidate_ref=selected),
        )
        source.completion.materialize_common(selected)
        assert set(source.batch_refs) == {b1_ref, b2_ref}

        list_calls = []
        impact_ref_calls = []
        delivery_ref_calls = []
        orig_impacts = source.impacts_repo.impacts_by_batch_refs
        orig_deliveries = source.side_delivery_rows

        def _forbid_list_impacts(*args, **kwargs):
            list_calls.append((args, kwargs))
            raise AssertionError("RecommendationSupport.batches should not call list_impacts")

        def _tracked_impacts(**kwargs):
            impact_ref_calls.append(list(kwargs["batch_refs"]))
            return orig_impacts(**kwargs)

        def _tracked_deliveries(key, batch_refs):
            delivery_ref_calls.append((key, list(batch_refs)))
            return orig_deliveries(key, batch_refs)

        with monkeypatch.context() as mp:
            mp.setattr(source.impacts_repo, "list_impacts", _forbid_list_impacts)
            mp.setattr(source.impacts_repo, "impacts_by_batch_refs", _tracked_impacts)
            mp.setattr(source, "side_delivery_rows", _tracked_deliveries)
            supports = RecommendationSupport(source, selected).batches("worse", "total_tardiness_hours")

        assert list_calls == []
        assert impact_ref_calls == [[b1_ref]]
        assert delivery_ref_calls == []
        assert [item["ref"] for item in supports] == [b1_ref]
    # 共同排齐批次的交期汇总是内核调用，关快照后再投影。
    common = source.completion.common(selected)
    assert common["common_completed_batch_refs"] == [b1_ref]

    # 无共同排齐批次（受理时无正式计划）：真实方向为 neutral，0 次 impacts / delivery 查询
    with store.snapshot():
        empty_source = DecisionSource(
            store,
            v1_run_ref,
            admitted_query=admit_decision_query(comparison_mode="admission_official"),
        )
        empty_source.completion.materialize_common(empty_source.selected_ref)
        empty_impact_calls = []
        empty_delivery_calls = []
        with monkeypatch.context() as mp:
            mp.setattr(
                empty_source.impacts_repo,
                "impacts_by_batch_refs",
                lambda **kw: empty_impact_calls.append(kw),
            )
            mp.setattr(
                empty_source,
                "side_delivery_rows",
                lambda *a, **kw: empty_delivery_calls.append((a, kw)),
            )
            assert RecommendationSupport(empty_source, empty_source.selected_ref).batches("neutral", "total_tardiness_hours") == []
        assert empty_impact_calls == [] and empty_delivery_calls == []
    empty_common = empty_source.completion.common(empty_source.selected_ref)
    assert empty_common["common_completed_batch_refs"] == []
    assert empty_common["metric_deltas"]["total_tardiness_hours"]["direction"] == "neutral"

    # C4-3：默认窗推荐候选与自身比较（资源指标零差值）时，window_row 与资源窗口批量测量 0 次
    from core.services.workbench.run.decision_resource_engine import DecisionResources

    window_row_calls = []
    prepare_calls = []
    orig_window_row = DecisionResources.window_row
    orig_prepare_windows = DecisionResources.prepare_windows

    def _tracked_window_row(self, key, ref, *args, **kwargs):
        window_row_calls.append((key, ref))
        return orig_window_row(self, key, ref, *args, **kwargs)

    def _tracked_prepare_windows(self, keys, resources, threshold):
        prepare_calls.append((list(keys), [row["ref"] for row in resources]))
        return orig_prepare_windows(self, keys, resources, threshold)

    client = api(case)
    with monkeypatch.context() as mp:
        mp.setattr(DecisionResources, "window_row", _tracked_window_row)
        mp.setattr(DecisionResources, "prepare_windows", _tracked_prepare_windows)
        own_summary = decision_summary(
            client, run_ref, selected_candidate_ref=selected, reference_candidate_ref=selected
        )["data"]["recommendation"]
    assert window_row_calls == [] and prepare_calls == []
    resource_diffs = [
        row for row in own_summary["current_comparison"]["all_differences"]
        if row["source"] == "archived_resource_calendar"
    ]
    assert resource_diffs and all(
        all(ref["kind"] == "collection" for ref in row["supporting_refs"]) for row in resource_diffs
    )



def test_default_window_resource_supports_measure_each_kind_in_one_batch(candidate_case, monkeypatch):
    """R1：正式版 v1 在 9 日排 B1（M1/O1）与 B2（M2/O2），采用后两道工序加长再排。默认窗推荐的资源依据从保存的占用按需测量：
    每类资源第一次取窗口时才在两侧把整类共同目录一次批量测量，两台设备、两名人员的日历各按类规整一批，不逐资源再扫；
    依据与同窗实时计算逐项一致。"""
    from core.services.workbench.facts.archived_calendar import ArchivedCalendar
    from core.services.workbench.run.decision_resource_engine import ResourceWindowMetrics
    from core.services.workbench.run.decision_source import DecisionSource
    from core.services.workbench.run.worker import WorkbenchRunWorker
    from tests.workbench.run_candidate_adoption_support import INTENT
    from tests.workbench.run_candidate_adoption_support import service as adoption_service
    from tests.workbench.run_decision_support import add_pair
    from web.read_cache import get_read_cache

    def _run(key):
        accepted = case.accept(key=key, settings=case.settings("B1", "B2"))
        finished = WorkbenchRunWorker(case.conn, clock=datetime.now, solve_host=SHARED_SOLVE_HOST).execute(
            accepted["run_ref"], admit_claim=nullcontext(True)
        )
        assert finished is not None and finished["state"] == "complete", finished
        return finished["run_ref"], finished["candidates"][0]["candidate_ref"]

    case = candidate_case
    add_pair(case)
    case.conn.execute("UPDATE Batches SET quantity=1 WHERE batch_id='B1'")
    case.conn.execute("UPDATE BatchOperations SET unit_us=7200000000 WHERE id=?", (case.op_id,))
    case.batch("B2", quantity=1)
    b2_op = case.operation("B2", unit_us=4 * HOUR_US, machine_id="M2", operator_id="O2")
    case.conn.commit()
    _, original = _run("r1-resource-support-v1")
    adopter = adoption_service(case.conn)
    preview = adopter.preview(original)
    assert preview["validation"]["can_adopt"], preview
    adopter.adopt(original, preview["write_context"]["write_token"], "r1-resource-support-adopt", INTENT)
    for op_id, unit_us in ((case.op_id, 3 * HOUR_US), (b2_op, 15 * HOUR_US // 2)):
        case.conn.execute("UPDATE BatchOperations SET unit_us=? WHERE id=?", (unit_us, op_id))
    case.conn.commit()
    run_ref, candidate = _run("r1-resource-support-again")
    client = api(case)
    query = {"comparison_mode": "admission_official", "selected_candidate_ref": candidate}

    calendar_batches = []
    orig_project = ArchivedCalendar.project

    def _tracked_project(self, resources, start, end, **options):
        calendar_batches.append(sorted(row["ref"] for row in resources))
        return orig_project(self, resources, start, end, **options)

    with monkeypatch.context() as mp:
        mp.setattr(ArchivedCalendar, "project", _tracked_project)
        default = decision_summary(client, run_ref, **query)["data"]["recommendation"]
    kind_refs = [sorted(case.ref(kind, code) for code in codes)
                 for kind, codes in (("machine", ("M1", "M2")), ("operator", ("O1", "O2")))]
    assert sorted(calendar_batches) == sorted(kind_refs)
    resource_backed = {row["metric_key"].split("_", 1)[0] for row in default["current_comparison"]["all_differences"]
                       if row["source"] == "archived_resource_calendar"
                       and any(ref["kind"] == "resource" for ref in row["supporting_refs"])}
    assert resource_backed == {"machine", "operator"}

    # 同一请求第二次读会命中 HTTP 读缓存；清掉后才真正按非默认窗走实时窗口测量。
    get_read_cache(client.application).clear()
    live_measured = []
    orig_prepare_keys = ResourceWindowMetrics.prepare_keys

    def _tracked_prepare_keys(self, keys):
        live_measured.append(sorted(keys))
        return orig_prepare_keys(self, keys)

    with monkeypatch.context() as mp:
        mp.setattr(DecisionSource, "is_default_window", property(lambda _source: False))
        mp.setattr(ResourceWindowMetrics, "prepare_keys", _tracked_prepare_keys)
        live = decision_summary(client, run_ref, **query)["data"]["recommendation"]
    assert live_measured, "非默认窗要实时测量两侧资源窗口"
    assert live == default
