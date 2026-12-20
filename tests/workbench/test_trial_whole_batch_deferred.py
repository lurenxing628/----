"""Trial adoption keeps the source's whole-batch material deferral, and a trial reads only the execution that can
still reach its source window."""

import json
from contextlib import nullcontext
from datetime import date, datetime

import pytest

from core.infrastructure.transaction import TransactionManager
from core.models.duration import DAY_US, HOUR_US
from core.models.workbench_batch_material import material_row_key, normalize_material_changes
from core.models.workbench_command import WorkbenchCommandRejected
from core.models.workbench_decision_history import admit_history_query
from core.models.workbench_run_candidate import RunCandidateReadScope
from core.services.workbench.batch.facts import BatchFacts
from core.services.workbench.batch.materials import WorkbenchBatchMaterialService
from core.services.workbench.batch.scope import BatchFactScope
from core.services.workbench.facts.candidate_store import CandidateStore
from core.services.workbench.facts.run_input_readonly import candidate_read_snapshot
from core.services.workbench.facts.trial_policy import load_draft_admission_head
from core.services.workbench.history.metrics import materialize_history_metrics, project_history_metrics
from core.services.workbench.history.reading import HistoryReader
from core.services.workbench.history_entries.catalog import read_history_snapshot_context
from core.services.workbench.history_entries.conditions_source import ConditionSource
from core.services.workbench.history_entries.packets import TrialPacket
from core.services.workbench.run.candidates import (
    WorkbenchRunCandidateQueryService,
    build_candidate_workspace_base,
    project_candidate_workspace_from_base,
)
from core.services.workbench.run.decision_queries import load_decision_details, normalize_filters
from core.services.workbench.run.decision_source import admit_decision_query
from core.services.workbench.run.preflight import PreflightService
from core.services.workbench.run.preflight_result import project_preflight_public_data
from core.services.workbench.run.worker import WorkbenchRunWorker
from data.repositories.workbench_preflight_facts_repo import WorkbenchPreflightFactsRepository
from tests._support.gantt_current_js import run_current_js
from tests._support.solve_host_support import SHARED_SOLVE_HOST
from tests.workbench.batch_support import delete_batch, withdraw_batch
from tests.workbench.execution_ledger_support import publish_official_plan
from tests.workbench.run_candidate_adoption_support import INTENT
from tests.workbench.run_candidate_adoption_support import service as candidate_adoption_service
from tests.workbench.run_decision_support import read_view
from tests.workbench.test_material_stage_release import add_requirement
from tests.workbench.trial_adoption_support import service as trial_adoption_service
from tests.workbench.trial_support import (
    batch_command,
    changed,
    create,
    load_verified_scenario,
    read_scenario,
    service,
    written_scenario,
)
from tests.workbench.trial_support import trial_case as trial_case


def operation_ref(case, op_id):
    return case.conn.execute("SELECT ref FROM WorkbenchPlanSourceRefs WHERE source_key=?",
                             (str(op_id),)).fetchone()[0]


def _deferred_refs(case, version):
    """这一版正式计划自己的待料工序（ScheduleDeferredOperations），按工序永久编号。"""
    return [row[0] for row in case.conn.execute(
        "SELECT operation_ref FROM ScheduleDeferredOperations WHERE version=? ORDER BY operation_ref", (version,))]


def test_trial_adoption_keeps_whole_batch_material_deferral_of_its_official_source(trial_case, monkeypatch):
    """B2 整批待料时从正式计划试调并采用：新正式计划照记 B2 的待料工序；采用请求的在线捕获从草稿准入归档整表借读，
    表行与按键索引就是归档实例自己的那一份，归档每张表只解码一次。"""
    from collections import Counter

    from core.services.workbench.facts import archived_calendar, archived_capture, production_capture

    case = trial_case
    case.batch("B2")
    waiting = case.operation(batch="B2")
    case.conn.execute("INSERT INTO Materials(material_id,name,unit) VALUES ('STEEL','钢材','件')")
    case.conn.commit()
    with TransactionManager(case.conn).transaction():
        batch_ref = case.ref("batch", "B2")
        scope = BatchFactScope(BatchFacts(case.conn, material_day=date.today().isoformat()), command=True,
                               mode="single_instance", target_ref=batch_ref)
        WorkbenchBatchMaterialService(case.conn).apply_normalized(scope, batch_ref, normalize_material_changes({
            "removed_keys": [], "rows": [{"row_key": None, "material_ref": case.ref("material", "STEEL"),
                                          "required_quantity": 3, "available_quantity": 0,
                                          "operation_ref": operation_ref(case, waiting), "arrivals": []}]}))
    accepted = case.accept(settings=case.settings("B1", "B2", material_strategy="stage"))
    candidate_ref = WorkbenchRunWorker(case.conn, clock=datetime.now, solve_host=SHARED_SOLVE_HOST).execute(accepted["run_ref"], admit_claim=nullcontext(True))["candidates"][0]["candidate_ref"]
    adopter = candidate_adoption_service(case.conn)
    preview = adopter.preview(candidate_ref)
    official = adopter.adopt(candidate_ref, preview["write_context"]["write_token"], "whole-batch-deferred-adopt",
                             INTENT)["data"]["official_plan"]
    # 正式计划只排了 B1，B2 整批待料：试调里没有 B2 的任务行，它只作为来源的待料批次跟着试调走。
    draft = create(case, {"base": {"plan_ref": official["plan_ref"]}}, key="whole-batch-deferred-trial")
    assert {task["batch_id"] for task in draft["tasks"]} == {"B1"}
    saved = service(case.conn).save(draft["draft_ref"], {"name": "Whole-batch deferral"},
                                    draft["write_context"]["write_token"], "whole-batch-deferred-save")["data"]
    trial_adopter = trial_adoption_service(case.conn)
    checked = trial_adopter.preview(saved["scenario_ref"])
    assert checked["validation"]["can_adopt"] is True, checked
    borrowed, decoded = [], Counter()
    original_use, original_rows = production_capture.ProductionFactsCapture.use_admitted_tables, archived_capture.table_rows

    def use_admitted(capture, archived):
        original_use(capture, archived)
        borrowed.append((capture, archived))

    def counted_rows(archive, name):
        decoded[(id(archive), name)] += 1
        return original_rows(archive, name)

    monkeypatch.setattr(production_capture.ProductionFactsCapture, "use_admitted_tables", use_admitted)
    for module in (archived_capture, archived_calendar, production_capture):
        monkeypatch.setattr(module, "table_rows", counted_rows)
    adopted = trial_adopter.adopt(saved["scenario_ref"], checked["write_context"]["write_token"],
                                  "whole-batch-deferred-trial-adopt", INTENT)["data"]["official_plan"]
    [(live, archived)] = borrowed
    for table, key in (("Machines", "machine_id"), ("Suppliers", "supplier_id"), ("OpTypes", "op_type_id")):
        assert live.tables[table] is archived.table(table), table
        assert live.index(table, key) is archived.index(table, key), table
    archive_decodes = {name: count for (archive, name), count in decoded.items() if archive == id(archived.archive)}
    assert {"WorkbenchEntityRefs", "Batches", "BatchOperations", "Machines", "OpTypes"} <= set(archive_decodes), decoded
    assert set(archive_decodes.values()) == {1}, archive_decodes
    batch_count, = case.conn.execute(
        "SELECT batch_count FROM ScheduleHistory WHERE version=?", (adopted["version"],)
    ).fetchone()
    # 新正式计划照样记下 B2 的待料工序，B2 仍算这版计划的批次。
    assert _deferred_refs(case, adopted["version"]) == [operation_ref(case, waiting)] and batch_count == 2
    # 从这版试调采用的正式计划再发起试调：B2 的待料成员按这一版自己的待料工序记录（ScheduleDeferredOperations）列出，
    # B2 与它的工序仍是现场同一永久身份，取现场原样，照常列为待料暂缓。
    again = create(case, {"base": {"plan_ref": adopted["plan_ref"]}}, key="whole-batch-deferred-trial-again")
    assert {task["batch_id"] for task in again["tasks"]} == {"B1"}
    assert [(row["operation_ref"], row["reason"]["message"]) for row in again["unplanned_operations"]] == [
        (operation_ref(case, waiting), "这道工序在基础方案中因待料暂缓安排。")]
    assert "operation_identity_changed" not in {item["code"] for item in again["validation"]["issues"]}


def test_trial_reads_only_execution_that_can_reach_its_source_window(trial_case):
    case = trial_case
    m2, o2 = case.ref("machine", "M2"), case.ref("operator", "O2")
    m3, o3 = case.ref("machine", "M3"), case.ref("operator", "O3")
    ops = {}
    for code in ("B2", "B3", "B4", "B5"):
        case.batch(code)
        ops[code] = case.operation(code)
    # v1 各工序分设备/时段排开，无同机同人重叠。
    publish_official_plan(case.conn, 1, [
        {"op_id": case.op_id, "machine_id": "M1", "operator_id": "O1",
         "start_time": "2026-09-09T08:00:00", "end_time": "2026-09-09T11:00:00"},
        {"op_id": ops["B2"], "machine_id": "M2", "operator_id": "O2",
         "start_time": "2026-09-09T08:00:00", "end_time": "2026-09-09T09:00:00"},
        {"op_id": ops["B3"], "machine_id": "M3", "operator_id": "O3",
         "start_time": "2026-09-09T08:00:00", "end_time": "2026-09-09T09:00:00"},
        {"op_id": ops["B4"], "machine_id": "M2", "operator_id": "O2",
         "start_time": "2026-09-09T09:00:00", "end_time": "2026-09-09T10:00:00"},
        {"op_id": ops["B5"], "machine_id": "M3", "operator_id": "O3",
         "start_time": "2026-09-09T09:00:00", "end_time": "2026-09-09T10:00:00"},
    ])
    case.conn.commit()
    refs = {code: operation_ref(case, op_id) for code, op_id in ops.items()}
    # B2 在 9 月 9 日整批报完工；B3 在 9 月 10 日 09:00 整批完工；
    # B5 先报了一条 9 月 10 日在 M2/O2 完工的记录又撤销，再按 9 月 9 日整批报完工。
    case.command("create", case.task(1, ops["B2"]), case.values(3, actual_start="2026-09-09T08:00:00",
        actual_end="2026-09-09T09:00:00", effective_processing_hours=1, actual_machine_ref=m2, actual_operator_ref=o2))
    case.command("create", case.task(1, ops["B3"]), case.values(3, actual_start="2026-09-10T08:00:00",
        actual_end="2026-09-10T09:00:00", effective_processing_hours=1, actual_machine_ref=m3, actual_operator_ref=o3))
    voided = case.command("create", case.task(1, ops["B5"]), case.values(3, actual_start="2026-09-10T08:00:00",
        actual_end="2026-09-10T09:00:00", effective_processing_hours=1, actual_machine_ref=m2,
        actual_operator_ref=o2))["data"]["rows"][0]
    case.command("report_void", voided["report_ref"], {"original_revision_ref": voided["revision_ref"],
                 "reason": "重复报工", "declared_operator": "班组长"})
    case.command("create", case.task(1, ops["B5"]), case.values(3, actual_start="2026-09-09T08:00:00",
        actual_end="2026-09-09T09:00:00", effective_processing_hours=1, actual_machine_ref=m3, actual_operator_ref=o3))
    # v2 起点 9 月 11 日晚于 B2/B3/B5 全部确认完工时刻，三批合法结案退出；未开工的 B1 与 B4 留在 v2 且不重叠，
    # 随后在 v2 上对 B4 登记已开工未完工报工。
    publish_official_plan(case.conn, 2, [
        {"op_id": case.op_id, "machine_id": "M1", "operator_id": "O1",
         "start_time": "2026-09-11T08:00:00", "end_time": "2026-09-11T11:00:00"},
        {"op_id": ops["B4"], "machine_id": "M2", "operator_id": "O2",
         "start_time": "2026-09-11T08:00:00", "end_time": "2026-09-11T09:00:00"},
    ])
    case.conn.commit()
    case.command("create", case.task(2, ops["B4"]), case.values(1, actual_start="2026-09-10T08:00:00",
        actual_end=None, effective_processing_hours=None, actual_machine_ref=m2, actual_operator_ref=o2))
    draft = create(case, {"base": {"plan_ref": case.plan_ref(2)}})
    head = load_draft_admission_head(service(case.conn).repo, draft["draft_ref"])
    scope = set(head["admission"]["execution"])
    # 9 月 11 日起点前全部已完工的 B2、B3 与只剩撤销报工伸进窗口的 B5 均不进入建草稿执行快照；在排的 B1、B4 在内。
    assert operation_ref(case, case.op_id) in scope and refs["B4"] in scope
    assert refs["B2"] not in scope and refs["B3"] not in scope and refs["B5"] not in scope

    # 把 B1 回拨到 9 月 10 日 08:00：落到 M2/O2（仅 B5 已撤销记录所在位置）无真实生产重叠；
    # 落到 M3/O3（B3 真实 08:00-09:00 占用位置）触发范围外补读并准确报 execution_resource_overlap。
    b1_index = next(i for i, task in enumerate(draft["tasks"]) if task["batch_id"] == "B1")
    on_voided = changed(case, draft, start="2026-09-10T08:00:00", machine="M2", operator="O2", task=b1_index,
                        key="trial-window-voided")
    assert "execution_resource_overlap" not in {item["code"] for item in on_voided["validation"]["issues"]}
    on_b3 = changed(case, on_voided, start="2026-09-10T08:00:00", machine="M3", operator="O3", task=b1_index,
                    key="trial-window-b3-01")
    assert "execution_resource_overlap" in {item["code"] for item in on_b3["validation"]["issues"]}


def _material_rows(case, batch_ref, op_ref, available, row_key=None):
    with TransactionManager(case.conn).transaction():
        scope = BatchFactScope(
            BatchFacts(case.conn, material_day=date.today().isoformat()),
            command=True,
            mode="single_instance",
            target_ref=batch_ref,
        )
        WorkbenchBatchMaterialService(case.conn).apply_normalized(
            scope,
            batch_ref,
            normalize_material_changes({
                "removed_keys": [],
                "rows": [{
                    "row_key": row_key,
                    "material_ref": case.ref("material", "STEEL"),
                    "required_quantity": 3,
                    "available_quantity": available,
                    "operation_ref": op_ref,
                    "arrivals": [],
                }],
            }),
        )


def _old_candidate_closed_out_since(case, key, **waiting):
    """旧候选里 B2（一道工序，``waiting`` 改它的字段）整批待料未排，只排了 B1；之后 B2 到料排入 v1，09-09 08:00—09:00
    在 M1/O1 报齐完工，随后随 v2（09-10 起只排 B1）整批结案退出正式计划。返回 (旧候选编号, B2 工序编号)。"""
    case.batch("B2")
    waiting_id = case.operation(batch="B2", **waiting)
    case.conn.execute("INSERT INTO Materials(material_id,name,unit) VALUES ('STEEL','钢材','件')")
    case.conn.commit()
    waiting_ref = operation_ref(case, waiting_id)
    b2_ref = case.ref("batch", "B2")
    _material_rows(case, b2_ref, waiting_ref, 0)

    # 1. 生成旧候选：B2 整批待料未排，只排了 B1。
    accepted = case.accept(
        key=key + "-old-run",
        settings=case.settings("B1", "B2", start_date="2026-09-09", material_strategy="stage"),
    )
    old_cand = WorkbenchRunWorker(case.conn, clock=datetime.now, solve_host=SHARED_SOLVE_HOST).execute(accepted["run_ref"], admit_claim=nullcontext(True))["candidates"][0]["candidate_ref"]

    # 2. B2 到料后排入 v1，09-09 报齐完工，随后随 v2（09-10 起只排 B1）结案退出正式计划。
    _material_rows(case, b2_ref, waiting_ref, 3, row_key=material_row_key(b2_ref, 1))
    adopter = candidate_adoption_service(case.conn)
    run_v1 = WorkbenchRunWorker(case.conn, clock=datetime.now, solve_host=SHARED_SOLVE_HOST).execute(
        case.accept(key=key + "-v1-run", settings=case.settings("B1", "B2", start_date="2026-09-09"))["run_ref"], admit_claim=nullcontext(True)
    )["candidates"][0]["candidate_ref"]
    v1_preview = adopter.preview(run_v1)
    v1 = adopter.adopt(run_v1, v1_preview["write_context"]["write_token"], key + "-v1-adopt", INTENT)["data"]["official_plan"]["version"]
    case.command(
        "create",
        case.task(v1, waiting_id),
        case.values(
            3,
            actual_start="2026-09-09T08:00:00",
            actual_end="2026-09-09T09:00:00",
            effective_processing_hours=1,
            actual_machine_ref=case.ref("machine", "M1"),
            actual_operator_ref=case.ref("operator", "O1"),
        ),
    )
    run_v2 = WorkbenchRunWorker(case.conn, clock=datetime.now, solve_host=SHARED_SOLVE_HOST).execute(
        case.accept(key=key + "-v2-run", settings=case.settings("B1", start_date="2026-09-10"))["run_ref"], admit_claim=nullcontext(True)
    )["candidates"][0]["candidate_ref"]
    v2_preview = adopter.preview(run_v2)
    adopter.adopt(run_v2, v2_preview["write_context"]["write_token"], key + "-v2-adopt", INTENT)
    return old_cand, waiting_id


def test_old_candidate_whole_batch_deferred_then_closed_out_clears_unplanned_and_history_deferral(trial_case):
    """R6 MINOR 1：旧候选整批待料批次后续到料报齐结案退出，试调草稿/保存/重读与历史指标的待料数及待料工时均归零且无 unknown。"""
    case = trial_case
    old_cand, waiting_id = _old_candidate_closed_out_since(case, "r6-deferred")
    waiting_ref = operation_ref(case, waiting_id)

    # 3. 从旧候选创建试调、调整 B1、保存、重读并正式采用。
    draft = create(case, {"base": {"candidate_ref": old_cand}}, key="r6-deferred-trial-create")
    assert draft["scope_complete"] is True
    assert draft["unplanned_operations"] == []
    closed_row, = draft["comparison"]["preparation_common"]["closed_out_operations"]
    assert closed_row["operation_ref"] == waiting_ref and closed_row["batch_id"] == "B2"
    assert closed_row["operation_effort"]["counted_in_after"] is True
    assert closed_row["operation_effort"]["frozen_reason"] is None
    assert closed_row["operation_effort"]["after"]["allocation_state"] == "completed"
    # 原待料、建稿前已报齐结案的 B2 没有试调行，它的真实完工仍是这次试调的工作：当前侧交付汇总照样数它。
    summary = draft["comparison"]["delivery_summary"]
    assert (summary["batch_count"], summary["closed_out_batch_count"]) == (2, 1)
    prep_after = draft["comparison"]["preparation_common"]["after"]
    assert prep_after["deferred_setup_hours"]["value"] == 0
    assert prep_after["deferred_setup_hours"]["unknown_count"] == 0
    assert prep_after["deferred_processing_hours"]["value"] == 0
    assert prep_after["deferred_processing_hours"]["unknown_count"] == 0
    assert draft["comparison"]["preparation_common"]["before"]["deferred_setup_hours"]["unknown_count"] == 1

    moved = changed(
        case, draft, start="2026-09-10T10:00:00", machine="M1", operator="O1", key="r6-deferred-trial-move"
    )
    assert moved["validation"]["issues"] == [], moved["validation"]
    saved = written_scenario(service(case.conn), service(case.conn).save(
        draft["draft_ref"],
        {"name": "Deferred closed out"},
        moved["write_context"]["write_token"],
        "r6-deferred-trial-save",
    ))
    assert saved["scope_complete"] is True and saved["unplanned_operations"] == []
    assert saved["comparison"]["delivery_summary"]["batch_count"] == 2
    closed_row, = saved["comparison"]["preparation_common"]["closed_out_operations"]
    assert closed_row["operation_ref"] == waiting_ref
    assert closed_row["operation_effort"]["counted_in_after"] is True
    assert closed_row["operation_effort"]["frozen_reason"] is None

    trial_adopter = trial_adoption_service(case.conn)
    checked = trial_adopter.preview(saved["scenario_ref"])
    assert checked["validation"]["can_adopt"] is True, checked
    adopted = trial_adopter.adopt(
        saved["scenario_ref"],
        checked["write_context"]["write_token"],
        "r6-deferred-trial-adopt",
        INTENT,
    )
    assert adopted["result"] == "committed", adopted

    # 4. 历史指标核验：待料工序数为 0，准备/加工待料工时均为 0 且无 unknown。
    entry_ref = "adoption:" + adopted["receipt_ref"]
    with TransactionManager(case.conn).transaction():
        _, _, anchors = read_history_snapshot_context(
            case.conn, admit_history_query({"timeline": "official"}, strict_json=True)[0], [entry_ref]
        )
        hist_query, common_window = admit_history_query(
            {
                "metric_keys": [
                    "deferred_operation_count",
                    "deferred_setup_hours",
                    "deferred_processing_hours",
                    "overdue_count",
                ],
                "range_start": "2026-09-09T08:00:00",
                "range_end": "2026-09-11T00:00:00",
            },
            strict_json=True,
        )
        reader = HistoryReader(case.conn, common_window=common_window)
        materialize_history_metrics(reader, anchors[entry_ref], hist_query)
    projected = project_history_metrics(reader, anchors[entry_ref], hist_query)["metrics"]
    assert projected["deferred_operation_count"]["value"] == 0
    assert projected["deferred_operation_count"]["state"] == "complete"
    assert projected["deferred_setup_hours"]["value"] == 0
    assert projected["deferred_setup_hours"]["unknown_count"] == 0
    assert projected["deferred_processing_hours"]["value"] == 0
    assert projected["deferred_processing_hours"]["unknown_count"] == 0
    # 结案的 B2 仍是这次试调的工作批次：采用历史的逾期指标覆盖它的结案实绩。
    assert projected["overdue_count"]["closed_out_batch_refs"] == [case.ref("batch", "B2")]
    assert projected["overdue_count"]["total_count"] == 2


def test_trial_before_effort_preserves_archived_remaining_after_void_and_external_closeout_clears_gaps(trial_case):
    """MINOR 4：撤销原候选结案报工后试调工时账 before 剩余量保持归档 0；外协待料工序结案退出时清空旧 data_gaps。"""
    case = trial_case
    case.batch("B2")
    b2_op = case.operation("B2", machine_id="M2", operator_id="O2", unit_us=HOUR_US)
    case.conn.execute("INSERT INTO Suppliers(supplier_id,name,status) VALUES ('S1','外协甲','active')")
    case.conn.execute("INSERT INTO OpTypes(op_type_id,name,category) VALUES ('EXT1','热处理','external')")
    case.conn.execute("INSERT INTO WorkbenchSupplierOpTypes(supplier_id,op_type_id) VALUES ('S1','EXT1')")
    case.conn.execute("INSERT INTO Materials(material_id,name,unit) VALUES ('STEEL','钢材','件')")
    case.conn.execute("INSERT INTO Parts(part_no,part_name) VALUES ('P_EXT','外协件')")
    case.conn.execute(
        "INSERT INTO PartOperations(part_no,seq,op_type_id,op_type_name,source,supplier_id,ext_us,status) "
        "VALUES ('P_EXT',1,'EXT1','热处理','external','S1',172800000000,'active')"
    )
    case.batch("B3", part_no="P_EXT")
    b3_ext = case.operation(
        "B3",
        seq=1,
        op_type_id="EXT1",
        op_type_name="热处理",
        source="external",
        setup_us=None,
        unit_us=None,
        machine_id=None,
        operator_id=None,
        supplier_id="S1",
        ext_us=2 * DAY_US,
    )
    case.conn.commit()
    b1_ref = operation_ref(case, case.op_id)
    b3_ext_ref = operation_ref(case, b3_ext)
    b3_batch_ref = case.ref("batch", "B3")

    # 1. 给 B3 外协工序设置缺料，并发布 v1（09-09 起含 B1、B2），在 09-09 报齐 B1。
    with TransactionManager(case.conn).transaction():
        scope = BatchFactScope(
            BatchFacts(case.conn, material_day=date.today().isoformat()),
            command=True,
            mode="single_instance",
            target_ref=b3_batch_ref,
        )
        WorkbenchBatchMaterialService(case.conn).apply_normalized(
            scope,
            b3_batch_ref,
            normalize_material_changes({
                "removed_keys": [],
                "rows": [{
                    "row_key": None,
                    "material_ref": case.ref("material", "STEEL"),
                    "required_quantity": 3,
                    "available_quantity": 0,
                    "operation_ref": b3_ext_ref,
                    "arrivals": [],
                }],
            }),
        )
    worker = WorkbenchRunWorker(case.conn, clock=datetime.now, solve_host=SHARED_SOLVE_HOST)
    adopter = candidate_adoption_service(case.conn)
    r_v1 = worker.execute(
        case.accept(key="m4-v1-run-request-01", settings=case.settings("B1", "B2", start_date="2026-09-09"))["run_ref"], admit_claim=nullcontext(True)
    )
    cand_v1 = r_v1["candidates"][0]["candidate_ref"]
    v1_prev = adopter.preview(cand_v1)
    v1 = adopter.adopt(cand_v1, v1_prev["write_context"]["write_token"], "m4-v1-adopt-req-01", INTENT)["data"]["official_plan"]
    b1_report = case.command(
        "create",
        case.task(v1["version"], case.op_id),
        case.values(3, actual_start="2026-09-09T08:00:00", actual_end="2026-09-09T10:00:00", effective_processing_hours=2.0),
    )["data"]["rows"][0]

    # 2. 生成旧候选（09-10 起含 B1、B2、B3，stage 模式）：B1 已结案（remaining=0），B3 外协待料（data_gaps 含 external_cycle_not_constructed）。
    old_cand = worker.execute(
        case.accept(
            key="m4-old-cand-req-01",
            settings=case.settings("B1", "B2", "B3", start_date="2026-09-10", material_strategy="stage"),
        )["run_ref"], admit_claim=nullcontext(True)
    )["candidates"][0]["candidate_ref"]
    # 公开工作区按公开键命名这条缺口（存储键 external_cycle_us 只在出口换一次）。
    with candidate_read_snapshot(case.conn):
        source, candidate_dto = WorkbenchRunCandidateQueryService(case.conn).load_workspace_source(old_cand)
    old_base, _ = build_candidate_workspace_base(source, candidate_dto=candidate_dto)
    old_workspace = project_candidate_workspace_from_base(old_base, RunCandidateReadScope(old_cand))
    b3_effort = next(row["operation_effort"] for row in old_workspace["unplanned_operations"]
                     if row["operation_ref"] == b3_ext_ref)
    assert [(gap["field"], gap["code"]) for gap in b3_effort["data_gaps"]] == [
        ("external_cycle_days", "external_cycle_not_constructed")]
    assert b3_effort["external_cycle_days"] is None

    # 3. 撤销 B1 报工（当前 remaining 变回 3）；同时 B3 到料后入计划并在 09-09 报齐结案。
    case.command(
        "report_void",
        b1_report["report_ref"],
        {"original_revision_ref": b1_report["revision_ref"], "reason": "误报撤销", "declared_operator": "班组长"},
    )
    with TransactionManager(case.conn).transaction():
        scope = BatchFactScope(
            BatchFacts(case.conn, material_day=date.today().isoformat()),
            command=True,
            mode="single_instance",
            target_ref=b3_batch_ref,
        )
        WorkbenchBatchMaterialService(case.conn).apply_normalized(
            scope,
            b3_batch_ref,
            normalize_material_changes({
                "removed_keys": [],
                "rows": [{
                    "row_key": material_row_key(b3_batch_ref, 1),
                    "material_ref": case.ref("material", "STEEL"),
                    "required_quantity": 3,
                    "available_quantity": 3,
                    "operation_ref": b3_ext_ref,
                    "arrivals": [],
                }],
            }),
        )
    r_v2 = worker.execute(
        case.accept(key="m4-v2-run-request-01", settings=case.settings("B1", "B2", "B3", start_date="2026-09-09"))["run_ref"], admit_claim=nullcontext(True)
    )
    cand_v2 = r_v2["candidates"][0]["candidate_ref"]
    v2_prev = adopter.preview(cand_v2)
    v2 = adopter.adopt(cand_v2, v2_prev["write_context"]["write_token"], "m4-v2-adopt-req-01", INTENT)["data"]["official_plan"]
    case.command(
        "create",
        case.task(v2["version"], b3_ext),
        case.external_values(3, actual_start="2026-09-09T08:00:00", actual_end="2026-09-09T11:00:00"),
    )

    # 4. 从旧候选创建试调：验证 B1 的 before.remaining_quantity==0 / after.remaining_quantity==3，
    #    且外协结案工序 B3 在 operation_effort 中 data_gaps 清空为 []。
    draft = create(case, {"base": {"candidate_ref": old_cand}}, key="m4-trial-create-01")
    unplanned_by_ref = {item["operation_ref"]: item for item in draft["unplanned_operations"]}
    assert b1_ref in unplanned_by_ref
    assert unplanned_by_ref[b1_ref]["operation_effort"]["before"]["remaining_quantity"] == 0
    assert unplanned_by_ref[b1_ref]["operation_effort"]["after"]["remaining_quantity"] == 3
    effort_items = {item["operation_ref"]: item for item in draft["operation_effort"]["items"]}
    assert b3_ext_ref in effort_items
    assert effort_items[b3_ext_ref]["requirement_role"] == "completed"
    assert effort_items[b3_ext_ref]["setup_state"] == "external"
    assert effort_items[b3_ext_ref]["remaining_quantity"] == 0
    assert effort_items[b3_ext_ref]["data_gaps"] == []
    assert b2_op > 0


def test_trial_adoption_preview_reports_no_eligible_operations_when_all_batches_closed_out(trial_case):
    """MINOR 5：试调方案所有批次均已整批完工结案时，采用预检返回明确业务原因 no_eligible_operations。"""
    case = trial_case
    worker = WorkbenchRunWorker(case.conn, clock=datetime.now, solve_host=SHARED_SOLVE_HOST)
    adopter = candidate_adoption_service(case.conn)
    r_v1 = worker.execute(case.accept(key="m5-v1-run-request-01", settings=case.settings("B1", start_date="2026-09-10"))["run_ref"], admit_claim=nullcontext(True))
    cand_v1 = r_v1["candidates"][0]["candidate_ref"]
    v1_prev = adopter.preview(cand_v1)
    v1 = adopter.adopt(cand_v1, v1_prev["write_context"]["write_token"], "m5-v1-adopt-req-01", INTENT)["data"]["official_plan"]

    # B1 提前在 09-09（早于 v1 窗口起点 09-10）整批完工结案。
    case.command(
        "create",
        case.task(v1["version"], case.op_id),
        case.values(3, actual_start="2026-09-09T08:00:00", actual_end="2026-09-09T11:00:00", effective_processing_hours=3.0),
    )

    draft = create(case, {"base": {"plan_ref": v1["plan_ref"]}}, key="m5-trial-create-01")
    saved = service(case.conn).save(
        draft["draft_ref"],
        {"name": "All closed out"},
        draft["write_context"]["write_token"],
        "m5-trial-save-req-01",
    )["data"]
    checked = trial_adoption_service(case.conn).preview(saved["scenario_ref"])
    assert checked["validation"]["can_adopt"] is False
    assert checked["validation"]["issues"] == [
        {
            "code": "no_eligible_operations",
            "message": "试调方案里的批次在建草稿时都已整批完工结案、撤出或删除，没有需要写入新正式计划的工序，正式计划没有改变。",
            "severity": "blocker",
        }
    ]


def test_trial_adoption_preview_splits_scenario_task_count_and_active_task_count(trial_case):
    """M3-1：混合结案试调方案预检拆出全量 scenario_task_count 与活跃写入 task_count，并与提交 row_count 对齐。"""
    case = trial_case
    case.batch("B2")
    case.operation("B2", machine_id="M2", operator_id="O2", unit_us=HOUR_US)
    case.conn.commit()
    worker = WorkbenchRunWorker(case.conn, clock=datetime.now, solve_host=SHARED_SOLVE_HOST)
    adopter = candidate_adoption_service(case.conn)
    r_v1 = worker.execute(
        case.accept(key="m3-1-v1-run-req-001", settings=case.settings("B1", "B2", start_date="2026-09-10"))["run_ref"], admit_claim=nullcontext(True)
    )
    cand_v1 = r_v1["candidates"][0]["candidate_ref"]
    v1_prev = adopter.preview(cand_v1)
    v1 = adopter.adopt(cand_v1, v1_prev["write_context"]["write_token"], "m3-1-v1-adopt-req-01", INTENT)["data"]["official_plan"]

    # B1 在 09-09（早于窗口起点 09-10）整批完工结案，B2 保持活跃。
    case.command(
        "create",
        case.task(v1["version"], case.op_id),
        case.values(3, actual_start="2026-09-09T08:00:00", actual_end="2026-09-09T11:00:00", effective_processing_hours=3.0),
    )

    draft = create(case, {"base": {"plan_ref": v1["plan_ref"]}}, key="m3-1-trial-create-01")
    assert draft["task_count"] == 2
    saved = service(case.conn).save(
        draft["draft_ref"],
        {"name": "Mixed closed out"},
        draft["write_context"]["write_token"],
        "m3-1-trial-save-0001",
    )["data"]
    trial_adopter = trial_adoption_service(case.conn)
    checked = trial_adopter.preview(saved["scenario_ref"])
    assert checked["validation"]["can_adopt"] is True
    assert checked["scenario_task_count"] == 2
    assert checked["task_count"] == 1
    adopted = trial_adopter.adopt(
        saved["scenario_ref"],
        checked["write_context"]["write_token"],
        "m3-1-trial-adopt-001",
        INTENT,
    )
    assert adopted["result"] == "committed"
    assert adopted["data"]["row_count"] == 1


def test_trial_adoption_preview_distinguishes_in_window_fixed_no_eligible_operations_message(trial_case):
    """M3-4.6：试调方案工序全在窗口内按实绩固定（非全部结案退出）时，返回精确的实绩固定/缺料文案。"""
    case = trial_case
    worker = WorkbenchRunWorker(case.conn, clock=datetime.now, solve_host=SHARED_SOLVE_HOST)
    adopter = candidate_adoption_service(case.conn)
    r_v1 = worker.execute(
        case.accept(key="m3-46-v1-run-req-01", settings=case.settings("B1", start_date="2026-09-09"))["run_ref"], admit_claim=nullcontext(True)
    )
    cand_v1 = r_v1["candidates"][0]["candidate_ref"]
    v1_prev = adopter.preview(cand_v1)
    v1 = adopter.adopt(cand_v1, v1_prev["write_context"]["write_token"], "m3-46-v1-adopt-req-1", INTENT)["data"]["official_plan"]

    # B1 在窗口内（09-09 11:00 > 09-09 00:00）完工，留在计划中按实绩固定，未结案退出。
    case.command(
        "create",
        case.task(v1["version"], case.op_id),
        case.values(3, actual_start="2026-09-09T08:00:00", actual_end="2026-09-09T11:00:00", effective_processing_hours=3.0),
    )

    draft = create(case, {"base": {"plan_ref": v1["plan_ref"]}}, key="m3-46-trial-create-1")
    saved = service(case.conn).save(
        draft["draft_ref"],
        {"name": "All in-window actual fixed"},
        draft["write_context"]["write_token"],
        "m3-46-trial-save-001",
    )["data"]
    checked = trial_adoption_service(case.conn).preview(saved["scenario_ref"])
    assert checked["validation"]["can_adopt"] is False
    assert checked["validation"]["issues"] == [
        {
            "code": "no_eligible_operations",
            "message": "试调方案里的工序均已按实绩固定或因缺料暂缓，没有需要调整采用的工序，正式计划没有改变。",
            "severity": "blocker",
        }
    ]


def _defer_b2_for_material(case, **batch_values):
    """B2 一道工序、钢材缺料：按阶段齐套排产时 B2 整批待料。返回这道工序的编号。"""
    case.batch("B2", **batch_values)
    waiting = case.operation(batch="B2")
    case.conn.execute("INSERT INTO Materials(material_id,name,unit) VALUES ('STEEL','钢材','件')")
    case.conn.commit()
    _materials(case, "B2", rows=[_steel(case, waiting, available=0, row_key=None)])
    return waiting


def _steel(case, op_id, *, available, row_key, arrivals=()):
    return {"row_key": row_key, "material_ref": case.ref("material", "STEEL"), "required_quantity": 3,
            "available_quantity": available, "operation_ref": operation_ref(case, op_id), "arrivals": list(arrivals)}


def _materials(case, code, *, rows):
    """经公开物料需求入口改一个批次的物料需求。"""
    batch_ref = case.ref("batch", code)
    with TransactionManager(case.conn).transaction():
        scope = BatchFactScope(BatchFacts(case.conn, material_day=date.today().isoformat()), command=True,
                               mode="single_instance", target_ref=batch_ref)
        WorkbenchBatchMaterialService(case.conn).apply_normalized(scope, batch_ref, normalize_material_changes({
            "removed_keys": [], "rows": list(rows)}))


def _candidate(case, key, *batch_ids, **settings):
    accepted = case.accept(key=key, settings=case.settings(*batch_ids, **settings))
    return WorkbenchRunWorker(case.conn, clock=datetime.now, solve_host=SHARED_SOLVE_HOST).execute(accepted["run_ref"], admit_claim=nullcontext(True))["candidates"][0]["candidate_ref"]


def _adopt_candidate(case, candidate_ref, key):
    adopter = candidate_adoption_service(case.conn)
    preview = adopter.preview(candidate_ref)
    assert preview["validation"]["can_adopt"] is True, preview["validation"]
    return adopter.adopt(candidate_ref, preview["write_context"]["write_token"], key, INTENT)["data"]["official_plan"]


def _save_and_adopt(case, draft, key):
    saved = written_scenario(service(case.conn), service(case.conn).save(draft["draft_ref"], {"name": key}, draft["write_context"]["write_token"],
                                    key + "-save"))
    adopter = trial_adoption_service(case.conn)
    checked = adopter.preview(saved["scenario_ref"])
    assert checked["validation"]["can_adopt"] is True, checked["validation"]
    adopted = adopter.adopt(saved["scenario_ref"], checked["write_context"]["write_token"], key + "-adopt", INTENT)
    assert adopted["result"] == "committed", adopted
    return saved, adopted


#: 待料工序记录在身份与所在批次、工序位置之外冻结的工作列：工序快照、数量口径、供应商与待料原因。
_DEFERRED_WORK_COLUMNS = (
    "op_type_name", "op_type_ref", "op_type_label", "source", "setup_us", "unit_us", "ext_us",
    "quantity", "batch_quantity", "quantity_basis", "quantity_reason", "supplier_id", "supplier_ref", "supplier_label",
    "reason",
)


@pytest.mark.parametrize("base_kind", ["candidate", "official"])
def test_trial_adoption_records_the_work_of_each_deferred_operation(trial_case, base_kind):
    """试调采用写新正式计划时，除排程行外也为每道待料工序冻结它的工作（工种与建稿时记下的工种标签、工时、目标量与
    批次量、供应商、待料原因），数量按建稿时的口径（trial_creation），落进新正式版的待料工序记录。"""
    case = trial_case
    waiting = _defer_b2_for_material(case)
    candidate_ref = _candidate(case, "deferred-work-run-" + base_kind, "B1", "B2", material_strategy="stage")
    base = ({"candidate_ref": candidate_ref} if base_kind == "candidate"
            else {"plan_ref": _adopt_candidate(case, candidate_ref, "deferred-work-v1")["plan_ref"]})
    draft = create(case, {"base": base}, key="deferred-work-trial-" + base_kind)
    _saved, adopted = _save_and_adopt(case, draft, "deferred-work-" + base_kind)
    version = adopted["data"]["official_plan"]["version"]
    assert _deferred_refs(case, version) == [operation_ref(case, waiting)]
    stored = case.conn.execute(
        "SELECT " + ", ".join(_DEFERRED_WORK_COLUMNS) + " FROM ScheduleDeferredOperations WHERE version=?", (version,)
    ).fetchall()
    assert [dict(zip(_DEFERRED_WORK_COLUMNS, row)) for row in stored] == [{
        "op_type_name": "Turning", "op_type_ref": case.ref("op_type", "T1"), "op_type_label": "Turning",
        "source": "internal", "setup_us": 0, "unit_us": HOUR_US // 4, "ext_us": None,
        "quantity": 3, "batch_quantity": 3, "quantity_basis": "trial_creation", "quantity_reason": None,
        "supplier_id": None, "supplier_ref": None, "supplier_label": None, "reason": "material_not_ready"}]


@pytest.mark.parametrize("base_kind", ["candidate", "official"])
def test_remark_change_on_deferred_batch_keeps_new_trial_adoptable(trial_case, base_kind):
    """整批待料的 B2 经公开批次更新只改了备注，之后从旧候选或正式计划新建并保存的试调照常通过采用预检并正式采用：
    备注不决定排产和工作内容，不算方案原工作变了。"""
    case = trial_case
    _defer_b2_for_material(case)
    candidate_ref = _candidate(case, "remark-deferred-run", "B1", "B2", material_strategy="stage")
    official = _adopt_candidate(case, candidate_ref, "remark-deferred-v1")
    batch_command(case, "B2", remark="供应商改了到货日")
    base = {"candidate_ref": candidate_ref} if base_kind == "candidate" else {"plan_ref": official["plan_ref"]}
    draft = create(case, {"base": base}, key="remark-deferred-trial-" + base_kind)
    assert {task["batch_id"] for task in draft["tasks"]} == {"B1"}
    _save_and_adopt(case, draft, "remark-deferred-" + base_kind)


@pytest.mark.parametrize("added", ["before_draft", "after_save"])
@pytest.mark.parametrize("base_kind", ["candidate", "official"])
def test_waiting_operation_added_to_a_participating_batch_blocks_adoption_as_work_changed(trial_case, base_kind, added):
    """B1 只有一道工序时按阶段齐套排产并采用成第 1 版正式计划，试调从这次候选或这版正式计划建稿。之后现场给参与本次试调
    的 B1 新增第 2 道，并挂上可用量为 0 的钢材需求：按阶段齐套它恰好待料，既不是方案里的行，也不是来源记下的待料成员。
    不论它是在建稿前还是保存方案后加的，采用预检只报方案原工作变了（scenario_work_changed），不把它当来源的待料工序写进
    新正式计划；保存后才加时，用保存后签发的写票确认采用也按同一原因 409 拒绝。正式计划停在第 1 版。"""
    case = trial_case
    case.conn.execute("INSERT INTO Materials(material_id,name,unit) VALUES ('STEEL','钢材','件')")
    case.conn.commit()
    candidate_ref = _candidate(case, "added-waiting-run-" + base_kind, "B1", material_strategy="stage")
    official = _adopt_candidate(case, candidate_ref, "added-waiting-v1-" + base_kind)

    def add_waiting():
        waiting = case.operation(seq=2)
        case.conn.commit()
        _materials(case, "B1", rows=[_steel(case, waiting, available=0, row_key=None)])

    if added == "before_draft":
        add_waiting()
    base = {"candidate_ref": candidate_ref} if base_kind == "candidate" else {"plan_ref": official["plan_ref"]}
    key = "added-waiting-" + base_kind + "-" + added
    draft = create(case, {"base": base}, key=key + "-trial")
    assert [task["batch_id"] for task in draft["tasks"]] == ["B1"]
    saved = service(case.conn).save(draft["draft_ref"], {"name": key}, draft["write_context"]["write_token"],
                                    key + "-save")["data"]
    adopter = trial_adoption_service(case.conn)
    if added == "after_save":
        before = adopter.preview(saved["scenario_ref"])
        assert before["validation"]["can_adopt"] is True, before["validation"]
        add_waiting()
    checked = adopter.preview(saved["scenario_ref"])
    assert checked["validation"]["can_adopt"] is False
    assert [item["code"] for item in checked["validation"]["issues"]] == ["scenario_work_changed"]
    if added == "after_save":
        with pytest.raises(WorkbenchCommandRejected) as blocked:
            adopter.adopt(saved["scenario_ref"], before["write_context"]["write_token"], key + "-adopt", INTENT)
        assert (blocked.value.code, blocked.value.status) == ("scenario_work_changed", 409)
    assert case.conn.execute("SELECT MAX(version) FROM ScheduleHistory").fetchone()[0] == official["version"]


def test_due_date_change_on_deferred_batch_reaches_official_trial_and_its_history(trial_case):
    """整批待料的 B2 交期经公开批次更新从 09-19 改到 09-21 后，从正式计划新建的试调按新交期显示，保存后照常正式采用；
    采用后的历史条件里 B2 的交期、待料计数与出处都指向草稿准入时的现场记录。"""
    case = trial_case
    waiting = _defer_b2_for_material(case, due_date="2026-09-19")
    official = _adopt_candidate(case, _candidate(case, "due-date-deferred-run", "B1", "B2", material_strategy="stage"),
                                "due-date-deferred-v1")
    batch_command(case, "B2", due_date="2026-09-21")
    draft = create(case, {"base": {"plan_ref": official["plan_ref"]}}, key="due-date-deferred-trial")
    deliveries = {row["batch_id"]: row for row in draft["impacts"]}
    assert deliveries["B2"]["due_date"] == "2026-09-21" and deliveries["B2"]["after"]["completion_state"] == "deferred"
    saved, adopted = _save_and_adopt(case, draft, "due-date-deferred")

    scenario = load_verified_scenario(case.conn, saved["scenario_ref"])
    conditions = ConditionSource(TrialPacket(saved["scenario_ref"], scenario.saved,
                                             scenario.head, scenario.rows, scenario.origin))
    facts = scenario.head["admission"]["facts"]
    b2_ref, waiting_ref = case.ref("batch", "B2"), operation_ref(case, waiting)
    batch_index = next(i for i, row in enumerate(facts.table("Batches")) if row["batch_id"] == "B2")
    op_index = next(i for i, row in enumerate(facts.table("BatchOperations")) if row["id"] == waiting)
    assert conditions.batches[b2_ref]["due_date"] == "2026-09-21"
    assert conditions.source("batches." + b2_ref + ".due_date", origin="original")["path"] == (
        f"head.admission.facts.tables.Batches[{batch_index}].due_date")
    assert conditions.operations[waiting_ref]["id"] == waiting
    assert conditions.source("operations." + waiting_ref, origin="original")["path"] == (
        f"head.admission.facts.tables.BatchOperations[{op_index}]")

    entry_ref = "adoption:" + adopted["receipt_ref"]
    with TransactionManager(case.conn).transaction():
        _, _, anchors = read_history_snapshot_context(
            case.conn, admit_history_query({"timeline": "official"}, strict_json=True)[0], [entry_ref]
        )
        hist_query, common_window = admit_history_query(
            {
                "metric_keys": ["expected_operation_count", "deferred_operation_count", "unplanned_operation_count"],
                "range_start": "2026-09-09T08:00:00",
                "range_end": "2026-09-11T00:00:00",
            },
            strict_json=True,
        )
        reader = HistoryReader(case.conn, common_window=common_window)
        materialize_history_metrics(reader, anchors[entry_ref], hist_query)
    metrics = project_history_metrics(reader, anchors[entry_ref], hist_query)["metrics"]
    assert metrics["deferred_operation_count"]["value"] == 1
    assert metrics["unplanned_operation_count"]["value"] == 0
    assert metrics["expected_operation_count"]["value"] == 1
    assert metrics["expected_operation_count"]["covered_operation_refs"] == sorted(
        [operation_ref(case, case.op_id), waiting_ref]
    )
    assert metrics["expected_operation_count"]["known_count"] == metrics["expected_operation_count"]["total_count"] == 2
    assert metrics["deferred_operation_count"]["known_count"] == metrics["deferred_operation_count"]["total_count"] == 2
    assert metrics["unplanned_operation_count"]["known_count"] == metrics["unplanned_operation_count"]["total_count"] == 2
    assert waiting_ref in metrics["deferred_operation_count"]["covered_operation_refs"]
    assert all(metrics[key]["state"] == "complete" and metrics[key]["source"]["path"] == "head.admission"
               for key in ("expected_operation_count", "deferred_operation_count", "unplanned_operation_count"))


_DEFERRED_IN_BASE = "这道工序在基础方案中因待料暂缓安排。"


def _arrives(day):
    return [{"arrival_date": day, "quantity": 3}]


def _readiness_day_trial(case, key, *, b1_wait, b2):
    """第 1 版正式计划按阶段齐套排产（09-09 至 09-25）：B1 排在 09-09 08:00 至 11:00；有 B2 时 B2 一道工序缺钢材、
    整批待料。之后经公开入口登记：``b1_wait`` 为 ``material`` 是 B1 钢材 09-30 到料、为 ``ready_date`` 是 B1 批次齐套日
    09-30，两者都把 B1 挪到 09-30 08:00；``b2`` 是 B2 钢材的到料日与可选的批次齐套日。返回挪完的草稿和 B2 那道工序。"""
    waiting = None if b2 is None else _defer_b2_for_material(case)
    if b2 is None:
        case.conn.execute("INSERT INTO Materials(material_id,name,unit) VALUES ('STEEL','钢材','件')")
        case.conn.commit()
    batches = ("B1",) if b2 is None else ("B1", "B2")
    official = _adopt_candidate(case, _candidate(case, key + "-run", *batches, material_strategy="stage"), key + "-v1")
    assert _deferred_refs(case, official["version"]) == ([] if b2 is None else [operation_ref(case, waiting)])
    if b1_wait == "material":
        _materials(case, "B1", rows=[_steel(case, case.op_id, available=0, row_key=None,
                                            arrivals=_arrives("2026-09-30"))])
    elif b1_wait == "ready_date":
        batch_command(case, "B1", ready_date="2026-09-30")
    if b2 is not None:
        _materials(case, "B2", rows=[_steel(case, waiting, available=0, arrivals=_arrives(b2["arrival"]),
                                            row_key=material_row_key(case.ref("batch", "B2"), 1))])
        if "ready_date" in b2:
            batch_command(case, "B2", ready_date=b2["ready_date"])
    draft = create(case, {"base": {"plan_ref": official["plan_ref"]}}, key=key + "-trial")
    assert [(task["batch_id"], task["end"]) for task in draft["tasks"]] == [("B1", "2026-09-09T11:00:00")]
    if b1_wait == "material":
        # 挪动前 B1 这一行仍在 09-09：按这一行结束的日子核料，提示写出实际比较的到料日 09-30 与 09-09，不写来源止日 09-25。
        assert {"code": "material_after_window", "message": "本序物料 2026-09-30 到齐，晚于本序最晚排到的日期 2026-09-09。",
                "severity": "blocker", "task_ref": draft["tasks"][0]["task_ref"]} in draft["validation"]["issues"]
    if b1_wait is not None:
        draft = changed(case, draft, start="2026-09-30T08:00:00", machine="M1", operator="O1", key=key + "-move")
    assert draft["validation"]["issues"] == [], draft["validation"]
    return draft, waiting


@pytest.mark.parametrize(("b1_wait", "b2"), [
    # 只有 B1：挪到 09-30 的这一行按它自己结束的日子核料。
    ("material", None),
    # B2 09-28 到料，仍晚于来源止日 09-25。
    ("material", {"arrival": "2026-09-28"}),
    # B1 改为等批次齐套日 09-30，B2 仍 09-28 到料。
    ("ready_date", {"arrival": "2026-09-28"}),
])
def test_stage_trial_row_moved_past_the_source_end_keeps_later_batches_deferred(trial_case, b1_wait, b2):
    """按工序齐套的试调按每道工序自己的判定日核待料与齐套：有试调行的看这一行结束的日子，没有行的看来源排产的止日。
    B1 已排未报工，现场登记它要等到 09-30 后挪到 09-30；原先整批待料的 B2 到料晚于来源止日，照常记为待料。采用后新版
    正式计划只把 B2 那道工序记为待料、记下来源的止日 09-25 和实际排到的 09-30 11:00，从新版建稿读得回 B2 的待料。"""
    case = trial_case
    draft, waiting = _readiness_day_trial(case, "readiness-day", b1_wait=b1_wait, b2=b2)
    _saved, adopted = _save_and_adopt(case, draft, "readiness-day")
    plan = adopted["data"]["official_plan"]
    assert _deferred_refs(case, plan["version"]) == ([] if b2 is None else [operation_ref(case, waiting)])
    policy, plan_end = case.conn.execute("SELECT material_policy_json,plan_end_time FROM ScheduleHistory WHERE version=?",
                                         (plan["version"],)).fetchone()
    assert (json.loads(policy)["end_date"], plan_end) == ("2026-09-25", "2026-09-30T11:00:00")
    again = create(case, {"base": {"plan_ref": plan["plan_ref"]}}, key="readiness-day-again")
    assert [(task["batch_id"], task["start"]) for task in again["tasks"]] == [("B1", "2026-09-30T08:00:00")]
    assert [(row["operation_ref"], row["reason"]["message"]) for row in again["unplanned_operations"]] == (
        [] if b2 is None else [(operation_ref(case, waiting), _DEFERRED_IN_BASE)])


@pytest.mark.parametrize(("b1_wait", "b2"), [
    # B1 不挪：行末 09-09 < B2 到料 09-15 < 来源止日 09-25，没有行的 B2 不按试调行的末日判待料。
    (None, {"arrival": "2026-09-15"}),
    # B1 挪到 09-30：B2 到料 09-15 < 来源止日 09-25 < B1 行末 09-30，没有行的 B2 也不按试调行的末日判待料。
    ("material", {"arrival": "2026-09-15"}),
    # B2 物料 09-15 已齐，只有批次齐套日 09-28 晚于来源止日：这只是本次不排它，不能记成正式待料。
    ("ready_date", {"arrival": "2026-09-15", "ready_date": "2026-09-28"}),
])
def test_stage_trial_cannot_leave_work_ready_inside_the_source_window_unarranged(trial_case, b1_wait, b2):
    """B2 原先整批待料，之后现场在来源排产窗口内补齐了它的物料：B2 那道工序已不算待料、必须安排。试调没有安排它，
    采用预检按“未覆盖全部工序”拦下，不会把它记成待料暂缓；批次齐套日晚于止日也不放宽这一条。"""
    case = trial_case
    draft, _waiting = _readiness_day_trial(case, "inside-window", b1_wait=b1_wait, b2=b2)
    if "ready_date" in b2:
        # 普通排产检查按来源同一组设置判 B2：齐套日 09-28 晚于这次排产止日 09-25，提示写出比较的这两个日期。
        tasks = project_preflight_public_data(PreflightService(case.conn).evaluate_input(
            case.settings("B1", "B2", material_strategy="stage"),
            material_day=date.today().isoformat(),
            evaluated_at=datetime(2026, 9, 10, 12),
        ))["tasks"]
        assert [row["issues"] for row in tasks if row["batch_id"] == "B2"] == [[{
            "code": "ready_after_window",
            "message": "这个批次 2026-09-28 齐套，晚于本序最晚排到的日期 2026-09-25，本次不排这道工序。",
        }]]
    saved = service(case.conn).save(draft["draft_ref"], {"name": "Inside-window arrival"},
                                    draft["write_context"]["write_token"], "inside-window-save")["data"]
    checked = trial_adoption_service(case.conn).preview(saved["scenario_ref"])
    assert checked["validation"]["can_adopt"] is False
    assert [item["code"] for item in checked["validation"]["issues"]] == ["scenario_scope_incomplete"]


def test_stage_trial_keeps_a_late_common_operation_of_a_split_batch_deferred(trial_case):
    """B2 按三件分件：第 1 序逐件排进第 1 版正式计划，第 2 序共同工序缺钢材、待料。之后 B2 的钢材 09-28 到料，B1 登记
    09-30 到料并挪到 09-30：没有行的共同工序仍按来源止日 09-25 判待料，草稿的分件完整性、采用预检和确认都放行，新版
    正式计划只把这道共同工序记为待料，从新版建稿读得回它。"""
    case = trial_case
    case.batch("B2")
    for piece in ("item-A", "item-B", "item-C"):
        case.operation("B2", seq=1, piece_id=piece, op_code="B2-" + piece)
    common = case.operation("B2", seq=2)
    case.conn.execute("INSERT INTO Materials(material_id,name,unit) VALUES ('STEEL','钢材','件')")
    case.conn.commit()
    _materials(case, "B2", rows=[_steel(case, common, available=0, row_key=None)])
    official = _adopt_candidate(case, _candidate(case, "piece-readiness-run", "B1", "B2", material_strategy="stage"),
                                "piece-readiness-v1")
    assert _deferred_refs(case, official["version"]) == [operation_ref(case, common)]
    _materials(case, "B2", rows=[_steel(case, common, available=0, arrivals=_arrives("2026-09-28"),
                                        row_key=material_row_key(case.ref("batch", "B2"), 1))])
    _materials(case, "B1", rows=[_steel(case, case.op_id, available=0, row_key=None, arrivals=_arrives("2026-09-30"))])
    draft = create(case, {"base": {"plan_ref": official["plan_ref"]}}, key="piece-readiness-trial")
    b1 = next(index for index, task in enumerate(draft["tasks"]) if task["batch_id"] == "B1")
    moved = changed(case, draft, task=b1, start="2026-09-30T08:00:00", machine="M1", operator="O1",
                    key="piece-readiness-move")
    assert moved["validation"]["issues"] == [], moved["validation"]
    _saved, adopted = _save_and_adopt(case, moved, "piece-readiness")
    plan = adopted["data"]["official_plan"]
    assert _deferred_refs(case, plan["version"]) == [operation_ref(case, common)]
    again = create(case, {"base": {"plan_ref": plan["plan_ref"]}}, key="piece-readiness-again")
    assert [(row["operation_ref"], row["reason"]["message"]) for row in again["unplanned_operations"]] == [
        (operation_ref(case, common), _DEFERRED_IN_BASE)]


def test_official_trial_reads_no_source_archive_for_deferral_inside_an_arranged_batch(trial_case, monkeypatch):
    """B1 第 2 道工序缺料、同批第 1 道照常排进正式计划：同批部分待料的批次有排程行，从这版正式计划建稿只读准入闭包，
    不读、不解码候选的来源存档。"""
    case = trial_case
    second = case.operation(seq=2)
    add_requirement(case, second, [])
    official = _adopt_candidate(case, _candidate(case, "partial-deferred-run", "B1", material_strategy="stage"),
                                "partial-deferred-v1")

    def forbid(*_args, **_kwargs):
        raise AssertionError("同批部分待料的正式计划建稿不读来源存档")

    monkeypatch.setattr(CandidateStore, "capture", forbid)
    draft = create(case, {"base": {"plan_ref": official["plan_ref"]}}, key="partial-deferred-trial")
    pending, = draft["unplanned_operations"]
    assert pending["operation_ref"] == operation_ref(case, second)
    assert pending["reason"]["message"] == "这道工序在基础方案中因待料暂缓安排。"


def test_deleted_deferred_batch_is_archived_from_the_bound_closure(trial_case, monkeypatch):
    """整批待料的 B2 在这版正式计划里：先从计划撤出，再经公开批量删除删掉（物料需求随批次一起清掉），之后从这版正式计划
    建稿：B2 仍按来源存档的原样列为未安排并报已删除或被替换，只作只读背景、不参与本次试调，不阻断草稿核对，B1 照常保存
    并正式采用，新正式版不复活 B2 的待料；建稿的归档直接取已绑定的闭包，不在写锁里另读批次切片。"""
    case = trial_case
    waiting = _defer_b2_for_material(case)
    official = _adopt_candidate(case, _candidate(case, "deleted-deferred-run", "B1", "B2", material_strategy="stage"),
                                "deleted-deferred-v1")
    withdraw_batch(case.conn, "B2")
    delete_batch(case.conn, "B2")

    def forbid(*_args, **_kwargs):
        raise AssertionError("已绑定闭包内的批次不再另读批次切片")

    monkeypatch.setattr(WorkbenchPreflightFactsRepository, "capture_batches", forbid)
    draft = create(case, {"base": {"plan_ref": official["plan_ref"]}}, key="deleted-deferred-trial")
    pending, = draft["unplanned_operations"]
    assert pending["operation_ref"] == operation_ref(case, waiting)
    assert pending["reason"] == {"code": "operation_identity_changed",
                                 "message": "这道工序在基础方案中没有安排，之后已删除或被替换。"}
    assert draft["validation"]["constraints_status"] == "valid", draft["validation"]
    _saved, adopted = _save_and_adopt(case, draft, "deleted-deferred")
    plan = adopted["data"]["official_plan"]
    assert _deferred_refs(case, plan["version"]) == []
    assert {row[0] for row in case.conn.execute("SELECT batch_id FROM ScheduleVersionBatches WHERE version=?",
                                                (plan["version"],))} == {"B1"}


@pytest.mark.parametrize("base_kind", ["candidate", "official"])
def test_deferred_member_reported_in_a_later_plan_blocks_an_old_base_trial(trial_case, base_kind):
    """旧候选与第 1 版正式计划都把 B2 整批待料；B2 次日到料排进第 2 版并报工 1/3。从旧候选或第 1 版建稿：B2 那道工序在
    试调里仍未安排，但已开工报工，不能用试调留着不排——核对报 execution_protected，未安排清单如实写已开工、报工。"""
    case = trial_case
    waiting = _defer_b2_for_material(case)
    old_candidate = _candidate(case, "reported-deferred-run", "B1", "B2", material_strategy="stage")
    v1 = _adopt_candidate(case, old_candidate, "reported-deferred-v1")
    _materials(case, "B2", rows=[_steel(case, waiting, available=3, row_key=material_row_key(case.ref("batch", "B2"), 1))])
    v2 = _adopt_candidate(case, _candidate(case, "reported-deferred-v2-run", "B1", "B2", start_date="2026-09-10"),
                          "reported-deferred-v2")
    machine, operator, start = case.conn.execute(
        "SELECT machine_id,operator_id,start_time FROM Schedule WHERE version=? AND op_id=?", (v2["version"], waiting)
    ).fetchone()
    reported = case.command("create", case.task(v2["version"], waiting), case.values(
        1, actual_start=start, actual_end=None, effective_processing_hours=None,
        actual_machine_ref=case.ref("machine", machine), actual_operator_ref=case.ref("operator", operator)))
    assert reported["result"] == "committed", reported
    base = {"candidate_ref": old_candidate} if base_kind == "candidate" else {"plan_ref": v1["plan_ref"]}
    draft = create(case, {"base": base}, key="reported-deferred-trial-" + base_kind)
    assert {task["batch_id"] for task in draft["tasks"]} == {"B1"}
    assert draft["validation"]["constraints_status"] == "blocked"
    protected = [item for item in draft["validation"]["issues"] if item["code"] == "execution_protected"]
    expected_msg = "B2 第1道（Turning）：这道工序已经开工、报工或完工，不能用试调改安排。"
    assert protected == [{
        "code": "execution_protected", "message": expected_msg, "severity": "blocker",
        "batch_id": "B2", "operation_ref": operation_ref(case, waiting),
    }]
    pending, = draft["unplanned_operations"]
    assert pending["operation_ref"] == operation_ref(case, waiting)
    assert pending["reason"] == {"code": "execution_protected", "message": expected_msg}


def _official_deferring_b2(case, key):
    """B1、B2 一起按阶段齐套排产并采用：正式计划只排 B1，记下 B2 整批待料的那道工序。返回这道工序的编号。"""
    waiting = _defer_b2_for_material(case)
    official = _adopt_candidate(case, _candidate(case, key + "-run", "B1", "B2", material_strategy="stage"),
                                key + "-adopt")
    assert _deferred_refs(case, official["version"]) == [operation_ref(case, waiting)]
    return waiting


def _run_against_official(case, key, *batch_ids):
    """受理并完成一次排产，经公开决策明细入口按排产时的正式计划对比它的全部工序。"""
    accepted = case.accept(key=key, settings=case.settings(*batch_ids, material_strategy="stage"))
    result = WorkbenchRunWorker(case.conn, clock=datetime.now, solve_host=SHARED_SOLVE_HOST).execute(accepted["run_ref"], admit_claim=nullcontext(True))
    assert result["state"] == "complete", result
    details, _ = read_view(load_decision_details, case.conn, result["run_ref"], "operations",
                           bind_snapshot=lambda scope, state: state,
                           filters=normalize_filters("operations"),
                           admitted_query=admit_decision_query(comparison_mode="admission_official"))
    return {row["operation_ref"]: row for row in details["items"]}


def test_official_deferral_outside_this_run_source_stays_out_of_its_comparison(trial_case):
    """正式计划把 B2 整批待料，将 B2 撤出当前在用底盘后只勾 B1 重排：本次来源里没有 B2 的工序，受理只记下在场工序的正式待料。排产照常完成，
    按正式计划对比的工序明细只有 B1，两侧都已安排。"""
    from tests.workbench.batch_support import withdraw_batch

    case = trial_case
    _official_deferring_b2(case, "outside-source-deferral")
    withdraw_batch(case.conn, "B2")
    rows = _run_against_official(case, "outside-source-deferral-b1-run", "B1")
    assert [(ref, row["before_state"]["status"], row["after_state"]["status"]) for ref, row in rows.items()] == [
        (operation_ref(case, case.op_id), "arranged", "arranged")]


def test_official_deferral_arranged_after_material_arrives_compares_deferred_to_arranged(trial_case):
    """正式计划把 B2 整批待料；B2 登记足量到料后两批一起重排：按正式计划对比，B2 那道工序排产时是待料、这次已安排，
    B1 两侧都已安排。"""
    case = trial_case
    waiting = _official_deferring_b2(case, "arranged-official-deferral")
    _materials(case, "B2", rows=[_steel(case, waiting, available=3,
                                        row_key=material_row_key(case.ref("batch", "B2"), 1))])
    rows = _run_against_official(case, "arranged-official-deferral-rerun", "B1", "B2")
    assert rows[operation_ref(case, case.op_id)]["before_state"] == {"status": "arranged", "reason": None}
    b2 = rows[operation_ref(case, waiting)]
    assert b2["before_state"] == {"status": "deferred", "reason": {
        "code": "material_deferred", "message": "排产时因缺料保留为待料未排。"}}
    assert b2["after_state"] == {"status": "arranged", "reason": None}
    assert b2["change_kinds"] == ["added", "status_changed"]


def _closed_out_changeover(common, waiting_ref, next_row_ref, *, overlap):
    """当前侧唯一的一次工种切换：前一段是没有试调行的 B2 结案实绩（没有安排编号），后一段是 B1 的安排。"""
    after = common["after"]
    [event] = after["events"]
    assert (event["previous_operation_ref"], event["previous_row_ref"], event["previous_segment_index"]) == (waiting_ref, None, 0)
    assert (event["previous_type"], event["next_type"], event["machine_label"]) == ("Milling", "Turning", "Lathe 1")
    assert (event["previous_start"], event["previous_end"]) == ("2026-09-09T08:00:00", "2026-09-09T09:00:00")
    assert event["next_row_ref"] == next_row_ref and event["overlap"] is overlap
    # 原安排侧只有候选排进的 B1，没有切换。
    assert common["before"]["events"] == []
    return after


def test_closed_out_member_without_trial_row_occupies_the_current_side(trial_case):
    """M2：旧候选里待料、建稿前已报齐结案的 B2 没有试调行，它在 M1/O1 的真实完工（09-09 08:00—09:00，铣削）仍是当前侧的
    实际占用：草稿容量的重叠工时与同时安排数、草稿/保存/重读方案的工种切换（前一段没有安排编号），以及采用后公开历史的
    设备忙时与工种切换都算上它。"""
    case = trial_case
    case.conn.execute("INSERT INTO OpTypes(op_type_id,name) VALUES ('T2','Milling')")
    case.conn.execute("INSERT INTO MachineOpTypes(machine_id,op_type_id) VALUES ('M1','T2')")
    case.conn.commit()
    old_cand, waiting = _old_candidate_closed_out_since(case, "m2-closed", op_type_id="T2", op_type_name="Milling")
    waiting_ref = operation_ref(case, waiting)

    # 1. 建稿：B1 原安排 09-09 08:00—11:00 在 M1/O1，与 B2 的真实完工重叠一小时，同时安排两道。
    draft = create(case, {"base": {"candidate_ref": old_cand}}, key="m2-closed-trial-create")
    [task] = draft["tasks"]
    assert (task["batch_id"], task["start"], task["end"]) == ("B1", "2026-09-09T08:00:00", "2026-09-09T11:00:00")
    assert [item["code"] for item in draft["validation"]["issues"]] == ["execution_resource_overlap"]
    resources = {(row["resource_type"], row["resource_ref"]): row for row in draft["capacity"]["resources"]}
    for kind, key in (("machine", "M1"), ("operator", "O1")):
        resource = resources[(kind, case.ref(kind, key))]
        assert resource["overlap_hours"] == 1.0 and resource["arranged_hours"] == 4.0
        assert resource["segments"] == [
            {"start": "2026-09-09T08:00:00", "end": "2026-09-09T09:00:00", "concurrent_operations": 2},
            {"start": "2026-09-09T09:00:00", "end": "2026-09-09T11:00:00", "concurrent_operations": 1},
        ]
    after = _closed_out_changeover(draft["comparison"]["changeover_common"], waiting_ref, task["row_ref"], overlap=True)
    assert after["conflict_count"] == 1 and draft["comparison"]["changeovers"] is None
    [conflict] = [item for item in after["issues"] if item["code"] == "arrangement_conflict"]
    assert (conflict["machine_ref"], conflict["machine_label"]) == (case.ref("machine", "M1"), "Lathe 1")
    assert (conflict["previous_operation_ref"], conflict["previous_row_ref"]) == (waiting_ref, None)
    assert (conflict["next_operation_ref"], conflict["next_row_ref"]) == (task["operation_ref"], task["row_ref"])
    assert (conflict["previous_start"], conflict["previous_end"], conflict["next_start"], conflict["next_end"]) == (
        "2026-09-09T08:00:00", "2026-09-09T09:00:00", "2026-09-09T08:00:00", "2026-09-09T11:00:00")
    # 试调工种切换 CSV 的当前侧汇总行把这次重叠的设备、两端工序与所属安排（背景实绩没有安排）及起止写进缺项说明。
    expected = (f"（设备 Lathe 1，设备编号 {case.ref('machine', 'M1')}：前序工序 {waiting_ref}（背景实绩，无安排） 2026-09-09 "
                f"08:00:00 至 2026-09-09 09:00:00；后序工序 {task['operation_ref']}（安排 {task['row_ref']}） 2026-09-09 08:00:00 至 2026-09-09 11:00:00）")
    run_current_js(r"""
const text = h.module('TrialExport.js').default.changeovers(sourceData.data).text; assert(text.includes(sourceData.expected), text);
""", {"data": draft, "expected": expected})

    # 2. 把 B1 挪到 09-10 10:00 后不再重叠：切换照样从 B2 的实绩算起，完整容量窗口也继续覆盖前一日 B2 的 1h 实绩。
    moved = changed(case, draft, start="2026-09-10T10:00:00", machine="M1", operator="O1", key="m2-closed-trial-move")
    assert moved["validation"]["issues"] == [], moved["validation"]
    _closed_out_changeover(moved["comparison"]["changeover_common"], waiting_ref, moved["tasks"][0]["row_ref"], overlap=False)
    assert moved["comparison"]["changeovers"] == 1 and moved["comparison"]["changeover_reason"] is None

    # 3. 保存后重读的方案按方案自己的行编号给出同一次切换，且改稿后草稿与方案两处完整容量窗与 time_scope 同源（均含 B2 1h + B1 3h = 4h）。
    saved = written_scenario(service(case.conn), service(case.conn).save(
        draft["draft_ref"], {"name": "Closed out actuals"}, moved["write_context"]["write_token"], "m2-closed-trial-save"
    ))
    for view in (moved, saved):
        assert (view["capacity"]["start"], view["capacity"]["end"]) == ("2026-09-09T08:00:00", "2026-09-10T13:00:00")
        assert (view["time_scope"]["start"], view["time_scope"]["end"]) == ("2026-09-09T08:00:00", "2026-09-10T13:00:00")
        view_res = {(row["resource_type"], row["resource_ref"]): row for row in view["capacity"]["resources"]}
        for kind, key in (("machine", "M1"), ("operator", "O1")):
            assert view_res[(kind, case.ref(kind, key))]["arranged_hours"] == 4.0
            assert view_res[(kind, case.ref(kind, key))]["occupied_hours"] == 4.0
    _closed_out_changeover(saved["comparison"]["changeover_common"], waiting_ref, saved["tasks"][0]["row_ref"],
                           overlap=False)
    assert saved["comparison"]["changeovers"] == 1

    # 4. 正式采用后，公开历史的设备忙时含 B2 的一小时实绩（B1 三小时），工种切换一次。
    trial_adopter = trial_adoption_service(case.conn)
    checked = trial_adopter.preview(saved["scenario_ref"])
    assert checked["validation"]["can_adopt"] is True, checked
    adopted = trial_adopter.adopt(saved["scenario_ref"], checked["write_context"]["write_token"], "m2-closed-trial-adopt", INTENT)
    assert adopted["result"] == "committed", adopted
    entry_ref = "adoption:" + adopted["receipt_ref"]
    with TransactionManager(case.conn).transaction():
        _, _, anchors = read_history_snapshot_context(
            case.conn, admit_history_query({"timeline": "official"}, strict_json=True)[0], [entry_ref]
        )
        hist_query, common_window = admit_history_query(
            {"metric_keys": ["machine_summed_load_hours", "machine_occupied_hours", "operator_summed_load_hours",
                             "type_changeover_count"],
             "range_start": "2026-09-09T08:00:00", "range_end": "2026-09-11T00:00:00"},
            strict_json=True,
        )
        reader = HistoryReader(case.conn, common_window=common_window)
        materialize_history_metrics(reader, anchors[entry_ref], hist_query)
    projected = project_history_metrics(reader, anchors[entry_ref], hist_query)["metrics"]
    for key in ("machine_summed_load_hours", "machine_occupied_hours", "operator_summed_load_hours"):
        assert (projected[key]["value"], projected[key]["state"]) == (4.0, "complete"), (key, projected[key])
    assert (projected["type_changeover_count"]["value"], projected["type_changeover_count"]["state"]) == (1, "complete")
    # 这次切换的前一段是 B2 的结案实绩，出处是草稿准入的执行快照。
    assert projected["type_changeover_count"]["source"]["path"] == "head.admission.execution"


def _split_b2(case):
    """B2 两件分件，都在 M2/O2：共同第 10 道、两件各一道第 20 道、共同第 30 道。返回按（件号, 工序号）的工序编号。"""
    case.batch("B2", quantity=2)
    ops = {(None, 10): case.operation("B2", seq=10, machine_id="M2", operator_id="O2")}
    for piece in ("item-A", "item-B"):
        ops[piece, 20] = case.operation("B2", seq=20, piece_id=piece, op_code="B2-" + piece, machine_id="M2",
                                        operator_id="O2")
    ops[None, 30] = case.operation("B2", seq=30, machine_id="M2", operator_id="O2")
    case.conn.execute("INSERT INTO Materials(material_id,name,unit) VALUES ('STEEL','钢材','件')")
    case.conn.commit()
    return ops


def _scheduled(case, candidate_ref):
    return {task["op_id"] for task in CandidateStore(case.conn).tasks(candidate_ref)}


def test_closed_out_batch_beside_a_split_batch_leaves_the_trial_piece_scope_to_participating_rows(trial_case):
    """旧候选按阶段齐套排了 B1 第 1 道与分件批次 B2 的全部工序，B1 第 2 道缺钢材待料未排；之后 B1 到料排进 v1、两道都在
    M1/O1 报齐完工，随 v2（09-10 起只排 B2）整批结案退出。从旧候选建稿：分件完整性只核参与本次试调的 B2，整批结案 B1 的
    实绩行与它原待料、现已完工的第 2 道都不算分件缺漏；草稿、保存与正式采用全程通过，新正式计划只写 B2 的四道工序。"""
    case = trial_case
    second = case.operation(seq=2)
    b2_ops = _split_b2(case)
    _materials(case, "B1", rows=[_steel(case, second, available=0, row_key=None)])
    old = _candidate(case, "split-closed-old-run", "B1", "B2", start_date="2026-09-09", material_strategy="stage")
    assert _scheduled(case, old) == {case.op_id, *b2_ops.values()}

    _materials(case, "B1", rows=[_steel(case, second, available=3,
                                        row_key=material_row_key(case.ref("batch", "B1"), 1))])
    v1 = _adopt_candidate(case, _candidate(case, "split-closed-v1-run", "B1", "B2", start_date="2026-09-09"),
                          "split-closed-v1-adopt")["version"]
    for op_id, start, end, hours in ((case.op_id, "2026-09-09T08:00:00", "2026-09-09T11:00:00", 3),
                                     (second, "2026-09-09T11:00:00", "2026-09-09T11:45:00", 0.75)):
        reported = case.command("create", case.task(v1, op_id), case.values(
            3, actual_start=start, actual_end=end, effective_processing_hours=hours,
            actual_machine_ref=case.ref("machine", "M1"), actual_operator_ref=case.ref("operator", "O1")))
        assert reported["result"] == "committed", reported
    _adopt_candidate(case, _candidate(case, "split-closed-v2-run", "B2", start_date="2026-09-10"), "split-closed-v2-adopt")

    draft = create(case, {"base": {"candidate_ref": old}}, key="split-closed-trial")
    assert draft["validation"]["issues"] == [], draft["validation"]
    b1 = next(task for task in draft["tasks"] if task["operation_ref"] == operation_ref(case, case.op_id))
    assert b1["execution_anchor"]["basis"] == "completed_actuals"
    saved, adopted = _save_and_adopt(case, draft, "split-closed-trial")
    assert saved["validation"]["issues"] == [], saved["validation"]
    assert read_scenario(case.conn, saved["scenario_ref"])["validation"]["issues"] == []
    version = adopted["data"]["official_plan"]["version"]
    assert {row[0] for row in case.conn.execute("SELECT op_id FROM Schedule WHERE version=?", (version,))} == set(
        b2_ops.values())


def test_split_batch_arranged_only_up_to_its_common_work_still_checks_its_split_stages(trial_case):
    """分件批次 B2 在共同第 10、15 道之后分两件做第 20 道，再汇合到共同第 30 道；钢材在第 15 道使用、缺料。旧候选按阶段
    齐套只排了共同第 10 道，第 15 道起整段待料。之后钢材到齐：B2 的试调行虽然只有共同工序，分件完整性仍按 B2 的全部
    工序核对，现已齐料的分件阶段不再算待料，草稿与保存都报分件范围缺漏。"""
    case = trial_case
    b2_ops = _split_b2(case)
    cut = case.operation("B2", seq=15, machine_id="M2", operator_id="O2")
    case.conn.commit()
    _materials(case, "B2", rows=[_steel(case, cut, available=0, row_key=None)])
    old = _candidate(case, "split-common-old-run", "B2", start_date="2026-09-09", material_strategy="stage")
    assert _scheduled(case, old) == {b2_ops[None, 10]}

    _materials(case, "B2", rows=[_steel(case, cut, available=3, row_key=material_row_key(case.ref("batch", "B2"), 1))])
    draft = create(case, {"base": {"candidate_ref": old}}, key="split-common-trial")
    saved = written_scenario(service(case.conn), service(case.conn).save(draft["draft_ref"], {"name": "Split common only"},
                                    draft["write_context"]["write_token"], "split-common-save"))
    for data in (draft, saved):
        assert "piece_scope_incomplete" in {item["code"] for item in data["validation"]["issues"]}, data["validation"]


def test_split_batch_scope_gap_blocks_only_its_own_batch_delivery(trial_case):
    """旧候选按阶段齐套选了健康普通批次 B1 与分件批次 B2：B1 第 1 道照常排在 09-09，B2 第 15 道缺钢材，只排了共同第
    10 道。之后钢材到齐：B2 的分件范围缺漏只记在 B2 名下，方案不能采用；B1 在草稿、保存返回与重开方案里都照常按原完工
    时刻按期交付，当前侧仍有一个已知交期的批次。"""
    case = trial_case
    b2_ops = _split_b2(case)
    cut = case.operation("B2", seq=15, machine_id="M2", operator_id="O2")
    case.conn.commit()
    _materials(case, "B2", rows=[_steel(case, cut, available=0, row_key=None)])
    old = _candidate(case, "split-sibling-old-run", "B1", "B2", start_date="2026-09-09", material_strategy="stage")
    assert _scheduled(case, old) == {case.op_id, b2_ops[None, 10]}

    _materials(case, "B2", rows=[_steel(case, cut, available=3, row_key=material_row_key(case.ref("batch", "B2"), 1))])
    draft = create(case, {"base": {"candidate_ref": old}}, key="split-sibling-trial")
    saved = written_scenario(service(case.conn), service(case.conn).save(draft["draft_ref"], {"name": "Split sibling"},
                                    draft["write_context"]["write_token"], "split-sibling-save"))
    for data in (draft, saved):
        assert data["validation"]["constraints_status"] == "blocked"
        assert [item["batch_id"] for item in data["validation"]["issues"]
                if item["code"] == "piece_scope_incomplete"] == ["B2"], data["validation"]
        deliveries = {row["batch_id"]: row for row in data["impacts"]}
        b1 = deliveries["B1"]
        assert b1["after"]["risk"] == "on_time", b1
        assert b1["new_finish_at"] == b1["after"]["planned_finish"] == b1["old_finish_at"] == "2026-09-09T11:00:00", b1
        assert "trial_constraints_blocked" not in b1["after"]["issues"]
        assert "trial_constraints_blocked" in deliveries["B2"]["after"]["issues"]
        assert data["comparison"]["delivery_summary"]["known_due_count"] == 1, data["comparison"]["delivery_summary"]
    # 候选归档的 B2 仍是未齐套，到料后现场改成齐套：采用预检在这条构造下先按方案原工作变了拦下。
    checked = trial_adoption_service(case.conn).preview(saved["scenario_ref"])
    assert checked["validation"]["can_adopt"] is False, checked["validation"]


def _split_b3_waiting(case):
    """B3 两件分件，都在 M3/O3：共同第 10 道（缺钢材）、两件各一道第 20 道、共同第 30 道。按阶段齐套第 10 道待料，其后全段
    因前道没排一起待料，整批没有排程行。返回第 10 道的工序编号。"""
    case.batch("B3", quantity=2)
    first = case.operation("B3", seq=10, machine_id="M3", operator_id="O3")
    for piece in ("item-A", "item-B"):
        case.operation("B3", seq=20, piece_id=piece, op_code="B3-" + piece, machine_id="M3", operator_id="O3")
    case.operation("B3", seq=30, machine_id="M3", operator_id="O3")
    case.conn.commit()
    _materials(case, "B3", rows=[_steel(case, first, available=0, row_key=None)])
    return first


def test_split_batch_quantity_changes_before_the_draft_are_reported_batch_by_batch(trial_case):
    """旧候选按阶段齐套选了普通批次 B1、全部排上的分件批次 B2 与整批待料、没有试调行的分件批次 B3。建稿前 B2、B3 都把
    数量从 2 改成 3，分件号个数和批次数量对不上：草稿、保存返回与重开的方案逐批各报一条分件范围缺漏（B2、B3），一个
    批次的问题不遮住另一个；普通批次 B1 不受连坐，照常按期交付。"""
    case = trial_case
    b2_ops = _split_b2(case)
    _split_b3_waiting(case)
    old = _candidate(case, "split-qty-old-run", "B1", "B2", "B3", start_date="2026-09-09", material_strategy="stage")
    assert _scheduled(case, old) == {case.op_id, *b2_ops.values()}
    for code in ("B2", "B3"):
        batch_command(case, code, quantity=3)
    draft = create(case, {"base": {"candidate_ref": old}}, key="split-qty-trial-create")
    saved = written_scenario(service(case.conn), service(case.conn).save(draft["draft_ref"], {"name": "Split quantity"},
                                    draft["write_context"]["write_token"], "split-qty-save-scenario"))
    for data in (draft, saved):
        assert [item["batch_id"] for item in data["validation"]["issues"]
                if item["code"] == "piece_scope_incomplete"] == ["B2", "B3"], data["validation"]
        b1 = next(row for row in data["impacts"] if row["batch_id"] == "B1")
        assert b1["after"]["risk"] == "on_time", b1
        assert "trial_constraints_blocked" not in b1["after"]["issues"], b1["after"]


def test_plain_batches_selected_with_a_healthy_split_batch_save_and_adopt(trial_case):
    """第 1 版正式计划按阶段齐套排了普通批次 B1、健康的分件批次 B2 与普通批次 B4：B4 第 1、2 道照常排上，第 3 道缺钢材
    待料；之后登记它 09-28 到料（晚于来源止日 09-25，仍是待料）。分件核对只看分件批次 B2，普通批次不因与它混选而报分件
    范围缺漏；草稿与保存都没有问题，正式采用照常通过（所选范围的分件前后关系含混选普通批次的前后序，B4 第 2 道仍接在
    第 1 道之后），新正式计划只把 B4 第 3 道记为待料。"""
    case = trial_case
    b2_ops = _split_b2(case)
    case.batch("B4")
    arranged = [case.operation("B4", seq=seq, machine_id="M3", operator_id="O3") for seq in (1, 2)]
    waiting = case.operation("B4", seq=3, machine_id="M3", operator_id="O3")
    case.conn.commit()
    _materials(case, "B4", rows=[_steel(case, waiting, available=0, row_key=None)])
    v1 = _candidate(case, "split-plain-v1-run", "B1", "B2", "B4", start_date="2026-09-09", material_strategy="stage")
    assert _scheduled(case, v1) == {case.op_id, *arranged, *b2_ops.values()}
    official = _adopt_candidate(case, v1, "split-plain-v1-adopt")
    assert _deferred_refs(case, official["version"]) == [operation_ref(case, waiting)]
    _materials(case, "B4", rows=[_steel(case, waiting, available=0, arrivals=_arrives("2026-09-28"),
                                        row_key=material_row_key(case.ref("batch", "B4"), 1))])
    draft = create(case, {"base": {"plan_ref": official["plan_ref"]}}, key="split-plain-trial-create")
    assert draft["validation"]["issues"] == [], draft["validation"]
    saved, adopted = _save_and_adopt(case, draft, "split-plain-trial")
    assert saved["validation"]["issues"] == [], saved["validation"]
    assert _deferred_refs(case, adopted["data"]["official_plan"]["version"]) == [operation_ref(case, waiting)]


@pytest.mark.parametrize("mode", ["save_then_adopt", "save_and_adopt"])
def test_r3_02_withdrawn_split_batch_excluded_from_base_issues_and_allows_adoption(trial_case, mode):
    """R3-02：正式计划中 B1 已排，B3（2 件、分件且全部待料）撤出后现场数量改为 3；从原正式计划建试调草稿：
    B3 在影响账单中为 reference_only 且 after=None；草稿 validation 为 valid（issues=[]，不含 B3 的
    piece_scope_incomplete），普通保存后正式采用与一步保存并采用均成功落盘。"""
    from core.services.workbench.trial.adoption import WorkbenchTrialSaveAndAdoptService
    from tests.workbench.trial_support import NOW
    from web.routes.workbench.write_context import admit_write_context, issue_write_context

    case = trial_case
    case.conn.execute("INSERT INTO Materials(material_id,name,unit) VALUES ('STEEL','钢材','件')")
    case.conn.commit()
    _split_b3_waiting(case)
    cand = _candidate(case, "r3-02-run-0001-" + mode, "B1", "B3", start_date="2026-09-09", material_strategy="stage")
    official = _adopt_candidate(case, cand, "r3-02-v1-00001-" + mode)
    withdraw_batch(case.conn, "B3")
    batch_command(case, "B3", quantity=3)

    draft = create(case, {"base": {"plan_ref": official["plan_ref"]}}, key="r3-02-trial-create-" + mode)
    impacts = {row["batch_id"]: row for row in draft["impacts"]}
    assert impacts["B3"]["membership_state"] == "reference_only"
    assert impacts["B3"]["after"] is None
    assert draft["validation"]["constraints_status"] == "valid", draft["validation"]
    assert draft["validation"]["issues"] == [], draft["validation"]

    if mode == "save_then_adopt":
        saved = service(case.conn).save(
            draft["draft_ref"], {"name": "R3-02 ordinary save"}, draft["write_context"]["write_token"], "r3-02-save-00001"
        )["data"]
        adopter = trial_adoption_service(case.conn)
        checked = adopter.preview(saved["scenario_ref"])
        assert checked["validation"]["can_adopt"] is True, checked["validation"]
        adopted = adopter.adopt(saved["scenario_ref"], checked["write_context"]["write_token"], "r3-02-adopt-0001", INTENT)
    else:
        sa = WorkbenchTrialSaveAndAdoptService(
            case.conn,
            integration_enabled=True,
            context_factory=issue_write_context,
            context_admitter=admit_write_context,
            clock=lambda: NOW,
        )
        checked = sa.preview_save_and_adopt(draft["draft_ref"], expected_revision=1)
        assert checked["validation"]["can_adopt"] is True, checked["validation"]
        adopted = sa.save_and_adopt(
            draft["draft_ref"],
            checked["write_context"]["write_token"],
            "r3-02-sa-adopt-1",
            {**INTENT, "name": "R3-02 save and adopt"},
        )
    assert adopted["result"] == "committed", adopted
    version = adopted["data"]["official_plan"]["version"]
    assert version == 2
    assert _deferred_refs(case, version) == []
    assert {
        row[0] for row in case.conn.execute("SELECT batch_id FROM ScheduleVersionBatches WHERE version=?", (version,))
    } == {"B1"}
