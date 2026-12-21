"""Run pure shared UI JavaScript contracts from the Python required gate."""

import json
import os
from contextlib import contextmanager, nullcontext
from datetime import datetime
from pathlib import Path
from urllib.parse import parse_qsl, urlencode

import pytest
from werkzeug.datastructures import MultiDict

from core.models.duration import DAY_US, HOUR_US
from core.models.objective import OBJECTIVE_SPECS, best_score_schema_for_spec
from core.services.report.plan_labels import NOT_APPLICABLE_LABEL, UNSPECIFIED_SUPPLIER_LABEL, planned_review_labels
from core.services.workbench.execution.progress import WorkbenchExecutionProgressService
from core.services.workbench.report.compact_facts import ReportPlanRow
from core.services.workbench.run.worker import WorkbenchRunWorker
from core.shared.local_datetime import datetime_to_us
from tests._support.node_runtime_support import run_node
from tests._support.solve_host_support import SHARED_SOLVE_HOST
from tests.workbench.batch_support import batch_route_client, post
from tests.workbench.decision_history_support import api, read
from tests.workbench.identity_metadata_support import insert_row
from tests.workbench.process_commands_support import source_input
from tests.workbench.resource_entity_support import run_resource
from tests.workbench.run_decision_support import operation_ref
from tests.workbench.trial_adoption_support import INTENT, saved_scenario
from tests.workbench.trial_adoption_support import service as trial_adoption
from tests.workbench.trial_support import (
    NOW,
    process_command,
    record_template_births,
    report_internal,
    run_and_adopt,
    settle_part_template,
    trial_case,
)
from web.routes.workbench.navigation_boot import read_navigation
from web.routes.workbench.navigation_metadata import NAVIGATION_RULES

ROOT = Path(__file__).resolve().parents[2]
TERMS_CONTRACT = "workbench-terms-and-ids.cjs"
HISTORY_CONTRACT = "workbench/decision_history_contract.cjs"
RUNTIME_REUSE_CONTRACT = "workbench/runtime_reuse_contract.cjs"
# 字段供应流程专门造出的条件：报工事实、范围外在制占着的正式安排、外协上下文记着的已删供应商、不重排成员、
# 单侧对照的缺资料行，以及算法实验设置；流程没走到其中任何一项，中文名核对就漏了它，直接失败。
HISTORY_FLOW_FIELDS = frozenset({
    "actual_start", "actual_end", "completed_quantity", "effective_processing_hours", "reserved_wall_hours",
    "supplier_facts", "frozen_member", "availability", "sort_strategy", "priority_weight", "due_weight", "ready_weight",
    "dispatch_mode", "dispatch_rule", "algo_mode", "search_depth_tier", "objective", "graph_analysis_mode",
    "primary_objective", "target_objectives", "objective_name", "auto_assign_enabled",
})


def _external_context_keeps_deleted_supplier(case):
    """B3 一道逐道外协工序，它冻结的外协上下文记着出生时外协段的供应商 S1；之后经公开命令把这道工序和工艺都改派
    给 S2、解除那个外协段并删掉 S1，上下文仍记着已删的 S1。"""
    conn = case.conn
    conn.execute("INSERT INTO OpTypes(op_type_id,name,category) VALUES ('EXT','Heat treatment','external')")
    for code in ("S1", "S2"):
        conn.execute("INSERT INTO Suppliers(supplier_id,name) VALUES (?,?)", (code, "Supplier " + code))
        conn.execute("INSERT INTO WorkbenchSupplierOpTypes(supplier_id,op_type_id) VALUES (?,'EXT')", (code,))
    conn.execute("INSERT INTO Parts(part_no,part_name) VALUES ('P2','External part')")
    insert_row(conn, "ExternalGroups", dict(group_id="EG", part_no="P2", start_seq=1, end_seq=1, merge_mode="separate",
                                            total_us=None, supplier_id="S1"))
    insert_row(conn, "PartOperations", dict(part_no="P2", seq=1, op_type_id="EXT", op_type_name="Heat treatment",
                                            source="external", supplier_id="S1", ext_group_id="EG", ext_us=2 * DAY_US,
                                            setup_us=None, unit_us=None, status="active"))
    case.batch("B3", part_no="P2")
    op_id = case.operation("B3", op_type_id="EXT", op_type_name="Heat treatment", source="external", supplier_id="S1",
                           machine_id=None, operator_id=None, setup_us=None, unit_us=None, ext_us=2 * DAY_US)
    conn.commit()
    settle_part_template(conn, "P2")
    record_template_births(conn, "B3")
    supplier = case.ref("supplier", "S2")
    response = post(batch_route_client(conn), "operation_update",
                    {"operation_ref": operation_ref(case, op_id), "fields": {"supplier_ref": supplier}},
                    key="history-fields-operation-supplier", ref=case.ref("batch", "B3"))
    assert response.status_code == 200 and response.get_json()["result"] == "committed", response.get_json()
    source = source_input(conn, "P2")
    source["operations"][0]["supplier_ref"] = supplier
    process_command(conn, "P2", "source_confirm", source, "history-fields-template-supplier")
    process_command(conn, "P2", "groups_confirm",
                    {"groups": [], "discard_group_refs": [case.ref("template_external_group", "EG")]},
                    "history-fields-discard-group")
    assert run_resource(conn, "supplier", "delete", {}, code="S1")["result"] == "committed"


def _run(case, key, *batch_ids, start_date):
    accepted = case.accept(key=key, settings=case.settings(*batch_ids, start_date=start_date, end_date="2026-09-20"))
    executed = WorkbenchRunWorker(case.conn, clock=lambda: NOW, solve_host=SHARED_SOLVE_HOST).execute(accepted["run_ref"], admit_claim=nullcontext(True))
    assert executed["state"] == "complete", executed
    return executed


def _history_entries(case):
    """一次排产和一次试调采用。排产时 B1 在制，有报工、预计完工、用料与到货；B2 在不重排时段里；B3 见
    ``_external_context_keeps_deleted_supplier``。试调方案取自正式计划发布前只排 B2 的候选，建稿时 B1 是范围外在制、
    占着正式安排，采用前 B1 报齐结案。返回排产编号和试调采用的历史条目。"""
    conn = case.conn
    _external_context_keeps_deleted_supplier(case)
    case.batch("B2")
    case.operation("B2", machine_id="M2", operator_id="O2", unit_us=HOUR_US)
    conn.execute("INSERT INTO Materials(material_id,name,unit) VALUES ('MAT1','Steel','kg')")
    requirement = conn.execute(
        "INSERT INTO BatchMaterials(batch_id,material_id,required_qty,available_qty,ready_status,reviewed_batch_quantity,"
        "quantity_review_required) VALUES ('B1','MAT1',3,3,'yes',3,0)"
    ).lastrowid
    conn.execute("INSERT INTO BatchMaterialArrivals(requirement_id,arrival_date,quantity) VALUES (?,'2026-09-08',3)",
                 (requirement,))
    conn.commit()
    early = _run(case, "history-fields-early-run", "B2", start_date="2026-09-12")["candidates"][0]["candidate_ref"]
    _, plan = run_and_adopt(case, "history-fields-plan", "B1", "B2", start_date="2026-09-09")
    report = dict(hours=1.0, machine="M1", operator="O1")
    report_internal(case, plan["version"], case.op_id, 1, start="2026-09-09T08:00:00", end="2026-09-09T09:00:00", **report)
    estimate = WorkbenchExecutionProgressService(conn, clock=lambda: NOW).set_finish_estimate(
        operation_ref(case, case.op_id), {"estimated_finish_at": "2026-09-10T15:00:00", "declared_operator": "调度员"},
        request_key="history-fields-finish-estimate")
    assert estimate["result"] == "committed", estimate
    saved = saved_scenario(case, {"base": {"candidate_ref": early}}, changed=False, suffix="history-fields")
    case.config(freeze_window_enabled="yes", freeze_window_days=3)
    run_ref = _run(case, "history-fields-run-all", "B1", "B2", "B3", start_date="2026-09-09")["run_ref"]
    report_internal(case, plan["version"], case.op_id, 2, start="2026-09-09T09:00:00", end="2026-09-09T10:00:00", **report)
    adopter = trial_adoption(conn)
    checked = adopter.preview(saved["scenario_ref"])
    assert checked["validation"]["can_adopt"] is True, checked["validation"]
    adopted = adopter.adopt(saved["scenario_ref"], checked["write_context"]["write_token"], "history-fields-trial-adopt", INTENT)
    assert adopted["result"] == "committed", adopted
    return run_ref, "adoption:" + adopted["receipt_ref"]


def history_condition_field_sets(directory):
    """决策历史契约核对的后端字段：真实历史详情（排产对照试调采用、单看这次排产）里生产条件与算法设置两组出现的全部
    字段，以及两个目标的生产评分顺序（``best_score_schema_for_spec``）。``directory`` 放这次流程的临时库。"""
    with contextmanager(trial_case.__wrapped__)(directory) as case:
        run_ref, adoption = _history_entries(case)
        client = api(case)
        fields = set()
        for query in ({"timeline": "official", "reference_run_ref": run_ref, "selected_entry_ref": adoption},
                      {"timeline": "run", "selected_entry_ref": "run:" + run_ref}):
            page, more = 1, True
            while more:
                comparison = read(client, comparison="same_conditions", metric_keys=["makespan_hours"],
                                  condition_page=page, condition_size=50, **query)["data"]["comparison"]
                fields.update(row["field"] for row in comparison["conditions"]["rows"] + comparison["configurations"]["rows"])
                page, more = page + 1, comparison["conditions"]["page"]["has_more"]
    assert HISTORY_FLOW_FIELDS <= fields, sorted(HISTORY_FLOW_FIELDS - fields)
    return {"fields": sorted(fields), "score_schemas": {
        name: [[part["key"], part["label"]] for part in best_score_schema_for_spec(OBJECTIVE_SPECS[name])] for name in ("min_overdue", "min_changeover")}}


def arrangement_executor_labels():
    """执行主体词表跨端对账用的后端说法：外协工序在本厂设备、人员位置写的“不适用”，没记外协供应商的说法，以及复盘与导出共用的
    计划资源格——``planned_review_labels`` 对一道外协排程行（记了供应商、没记供应商）写出的 ``planned_resource_label``。
    行按 ``WorkbenchReportFactsRepository.plan_rows`` 的列构造：外协工序不占本厂设备人员，设备、人员列与名称都为空。"""
    start, end = "2026-10-09T08:00:00", "2026-10-11T08:00:00"

    def external_row(supplier_ref, supplier_label):
        return ReportPlanRow(
            operation_ref="o" * 48,
            task_ref="t" * 48,
            task_plan_ref="p" * 48,
            batch_id="B1",
            op_code="B1_10",
            op_type_name="电镀",
            source="external",
            supplier_ref=supplier_ref,
            supplier_label=supplier_label,
            start_us=datetime_to_us(datetime.fromisoformat(start)),
            end_us=datetime_to_us(datetime.fromisoformat(end)),
            start_time=start,
            end_time=end,
            machine_id=None,
            operator_id=None,
            machine_name=None,
            operator_name=None,
        )
    return {"not_applicable": NOT_APPLICABLE_LABEL, "unassigned_supplier": UNSPECIFIED_SUPPLIER_LABEL,
            "planned_resource": [
                {"supplier_label": label, "planned_resource_label": planned_review_labels(external_row(ref, label))["planned_resource_label"]}
                for ref, label in (("S1", "精密外协厂"), (None, None))]}


def cold_navigation_samples():
    """壳层冷链接定位契约用的地址：每个地址都经真实 ``read_navigation`` 准入，Node 侧按它设置地址栏，并把准入结果作为
    ``boot.navigation``。``locate`` 里的地址应启动甘特定位，``stay`` 里的地址照常打开、不启动定位。"""
    plan, run, candidate, target = "a" * 48, "b" * 48, "c" * 48, "e" * 48
    candidate_scope = {"run_ref": run, "candidate_ref": candidate}
    groups = {
        "locate": (("gantt", {"plan_ref": plan, "selected_task_ref": target}),
                   ("gantt", {"plan_ref": plan, "selected_batch_ref": target}),
                   ("gantt", dict(candidate_scope, selected_row_ref=target)),
                   ("gantt", dict(candidate_scope, operation_ref=target)),
                   ("delay", dict(candidate_scope, selected_row_ref=target)),
                   ("delay", dict(candidate_scope, operation_ref=target))),
        # 候选甘特只带批次、只有排产没有具体候选，选择方案页不画甘特，交付风险的正式计划变体不认工序焦点；
        # 报表与复盘不带计划版本时跟随最新正式计划照常打开。
        "stay": (("gantt", dict(candidate_scope, selected_batch_ref=target)),
                 ("gantt", {"run_ref": run, "selected_row_ref": target}),
                 ("analysis", dict(candidate_scope, selected_row_ref=target, operation_ref=target, selected_batch_ref=target)),
                 ("delay", {"plan_ref": plan, "selected_task_ref": target}),
                 ("reports", {"topic": "records"}), ("review", {"scope": {"query": "B1"}})),
    }
    samples = {}
    for group, entries in groups.items():
        samples[group] = []
        for view, context in entries:
            query = urlencode({"view": view, "nav": json.dumps({"version": 1, "view": view, "context": context})})
            samples[group].append({"url": "/workbench?" + query, "navigation": read_navigation(view, MultiDict(parse_qsl(query)))})
    return samples


@pytest.mark.parametrize("name", ("workbench-format.cjs", TERMS_CONTRACT, "workbench-density.cjs", "workbench-guards.cjs",
                                  "workbench/analysis_ui_contract.cjs", "workbench/dashboard_analysis_pagination_contract.cjs",
                                  "workbench/ui_refinement_reports_review_contract.cjs",
                                  "workbench/batch_summary_contract.cjs",
                                  RUNTIME_REUSE_CONTRACT, "workbench/quota_revision_contract.cjs", "workbench/resource_rail_presentation_contract.cjs",
                                  "workbench-calendar-zero-hours.cjs", "workbench/notice_ownership_contract.cjs",
                                  "workbench/scheduling_preferences_contract.cjs", "workbench/gantt_graph_contract.cjs",
                                  "workbench/decision_comparison_contract.cjs", "workbench/decision_resource_contract.cjs",
                                  "workbench/decision_preparation_contract.cjs", HISTORY_CONTRACT,
                                  "workbench/system_source_contract.cjs", "workbench/delay_diagnosis_contract.cjs"))
def test_shared_ui_node_contract(name, tmp_path_factory):
    # 导航契约读后端唯一的受控导航声明，不在测试里另存一份；冷链接样本经后端地址准入；历史契约的条件字段取自真实历史响应；
    # 词表契约的执行主体说法取自后端计划资源格的真实输出。
    env = dict(os.environ, WORKBENCH_NAVIGATION_RULES=json.dumps(NAVIGATION_RULES))
    if name == TERMS_CONTRACT:
        env["WORKBENCH_ARRANGEMENT_EXECUTOR_LABELS"] = json.dumps(arrangement_executor_labels())
    if name == RUNTIME_REUSE_CONTRACT:
        env["WORKBENCH_COLD_NAVIGATION"] = json.dumps(cold_navigation_samples())
    if name == HISTORY_CONTRACT:
        fields = history_condition_field_sets(tmp_path_factory.mktemp("history-condition-fields"))
        env["WORKBENCH_HISTORY_CONDITION_FIELDS"] = json.dumps(fields)
    run_node([ROOT / "tests" / name], cwd=ROOT, env=env)
