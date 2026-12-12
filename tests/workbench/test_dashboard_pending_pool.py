"""值班台「待排批次」：待排池只算没有排入当前正式计划（含待料）、也没有报工的批次；已排入当前计划、待料、已开工或
已结案的批次不再挂在待排里。"""

from core.models.content import content_text
from core.models.workbench_command import WorkbenchCommandOutcome
from core.services.workbench.execution.production_report import WorkbenchProductionReportService
from data.repositories.schedule_version_archive_repo import LIVE_VERSION_BATCH_IDS_SQL
from data.repositories.workbench_command_repo import WorkbenchCommandRepository
from tests.workbench.dashboard_support import NOW, api
from tests.workbench.dashboard_support import dashboard_case as _dashboard_case  # noqa: F401
from tests.workbench.execution_ledger_support import PLAN_INTENT, official_plan_ref, publish_official_plan
from tests.workbench.plan_catalog_support import ensure_history_head, insert_schedule_rows

BASE = "/api/workbench/v1/dashboard"


def _batch(case, batch):
    case.conn.execute("INSERT INTO Batches(batch_id,part_no,part_name,quantity,due_date,ready_status) "
                      "VALUES (?,'DP1','Part',2,'2026-09-12','no')", (batch,))
    return case.conn.execute("INSERT INTO BatchOperations(op_code,batch_id,seq,op_type_id,op_type_name,source,unit_hours,setup_hours) "
                             "VALUES (?,?,1,'DT1','Turning','internal',0.5,0)", ("OP-" + batch, batch)).lastrowid


def _report(case, version, op_id, quantity, start, end):
    """按生产报工入口给指定正式版本里这道工序报工。"""
    task = case.conn.execute("SELECT task_ref FROM Schedule WHERE version=? AND op_id=?", (version, op_id)).fetchone()[0]
    ref = lambda kind: case.conn.execute("SELECT ref FROM WorkbenchEntityRefs WHERE kind=? AND active=1", (kind,)).fetchone()[0]
    from types import SimpleNamespace

    noop = SimpleNamespace(confirm=lambda _snap: None, confirm_live=lambda: None)
    case.counter += 1
    WorkbenchProductionReportService(case.conn, clock=lambda: NOW).execute("create", task, {
        "actual_start": start, "actual_end": end, "completed_quantity": quantity,
        "effective_processing_hours": 1.0, "actual_machine_ref": ref("machine"), "actual_operator_ref": ref("operator"),
        "remark": ""}, request_key=f"pending-pool-report-{case.counter:08d}", admit_context=lambda *_: noop)


def _publish_stage_v2(conn, rows, *, deferred_op_ids, version=2):
    """在同一发布事务里写入分阶段策略的正式版本（含待料工序清单），不事后改写 ScheduleHistory。"""
    candidate_ref, run_ref = format(0xC0000000 + version, "048x"), format(0xA0000000 + version, "048x")
    request_key = f"fixture-plan-adopt-{version:04d}"
    adopted_at = "2026-09-10T07:00:00"
    baseline_version = version - 1
    baseline_ref = official_plan_ref(conn, baseline_version)
    baseline_count = conn.execute("SELECT COUNT(*) FROM Schedule WHERE version=?", (baseline_version,)).fetchone()[0]
    conn.execute("INSERT INTO ScheduleVersionSeq(version) VALUES (?)", (version,))
    plan_ref = ensure_history_head(
        conn,
        version,
        schedule_time=adopted_at,
        adopted_at=adopted_at,
        request_key=request_key,
        declared_operator=PLAN_INTENT["declared_operator"],
        application_operator="local-os-user",
        reason=PLAN_INTENT["reason"],
        source_kind="candidate_adoption",
        source_ref=candidate_ref,
        source_label="方案 1",
        run_ref=run_ref,
        accepted_at=adopted_at,
        finished_at=adopted_at,
        baseline_version=baseline_version,
        baseline_ref=baseline_ref,
        baseline_kind="admission_official",
        baseline_captured_at=adopted_at,
        baseline_captured_task_count=baseline_count,
        material_policy={"ready_check": True, "material_strategy": "stage",
                         "start_date": "2026-09-10", "end_date": "2026-09-10"},
        deferred_op_ids=deferred_op_ids,
    )
    insert_schedule_rows(
        conn, version, [{**row, "op_type_ref": None, "op_type_label": None} for row in rows]
    )
    official = {"plan_ref": plan_ref, "version": version, "kind": "official", "is_current_official": True,
                "baseline_ref": baseline_ref, "source_run_ref": run_ref}
    WorkbenchCommandRepository(conn).insert(
        request_key=request_key, receipt_ref=format(0xB0000000 + version, "032x"), action="scheduling.candidate.adopt",
        context_ref=candidate_ref, input_json=content_text(PLAN_INTENT, json_input=True),
        outcome=WorkbenchCommandOutcome("committed", {"candidate_ref": candidate_ref, "run_ref": run_ref,
                                                      "official_plan": official, "row_count": len(rows)}),
    )


def test_pending_pool_counts_only_batches_neither_in_the_current_plan_nor_reported(dashboard_case):
    case = dashboard_case
    _batch(case, "DB2")
    _batch(case, "DB6")
    deferred = _batch(case, "DB3")
    req_id = case.conn.execute(
        "INSERT INTO BatchMaterials(batch_id,material_id,required_qty,available_qty,ready_status) "
        "VALUES ('DB3','DMAT',10,0,'no')"
    ).lastrowid
    case.conn.execute(
        "INSERT INTO BatchMaterialStages(requirement_id,operation_id) VALUES (?,?)",
        (req_id, deferred),
    )
    closed_op = _batch(case, "DB4")
    started_op = _batch(case, "DB5")
    # 合法发布 v2（含 DB1 与 unit_hours=0.5 匹配 1 小时排程段的 DB4/DB5），不往已发布 v1 事后补插行。
    publish_official_plan(
        case.conn,
        2,
        [
            {"op_id": case.op, "machine_id": "DM1", "operator_id": "DO1",
             "start_time": "2026-09-09T08:00:00", "end_time": "2026-09-09T10:00:00"},
            {"op_id": closed_op, "machine_id": "DM1", "operator_id": "DO1",
             "start_time": "2026-09-09T10:00:00", "end_time": "2026-09-09T11:00:00"},
            {"op_id": started_op, "machine_id": "DM1", "operator_id": "DO1",
             "start_time": "2026-09-09T11:00:00", "end_time": "2026-09-09T12:00:00"},
        ],
        adopted_at="2026-09-09T07:00:00",
    )
    case.conn.commit()
    _report(case, 2, closed_op, 2, "2026-09-09T10:00:00", "2026-09-09T11:00:00")
    # v3 从次日起排：保留未开工的 DB1、DB5，同事务记录 DB3 待料；DB4 已在 09-09 整批完工合法结案退出；DB2、DB6 仍待排。
    _publish_stage_v2(
        case.conn,
        [
            {"op_id": case.op, "machine_id": "DM1", "operator_id": "DO1",
             "start_time": "2026-09-10T08:00:00", "end_time": "2026-09-10T10:00:00"},
            {"op_id": started_op, "machine_id": "DM1", "operator_id": "DO1",
             "start_time": "2026-09-10T10:00:00", "end_time": "2026-09-10T11:00:00"},
        ],
        deferred_op_ids=[deferred],
        version=3,
    )
    case.conn.commit()
    # 发布合法 v3 后再对 v3 中的 DB5 登记部分报工。
    _report(case, 3, started_op, 1, "2026-09-10T10:00:00", "2026-09-10T11:00:00")

    sql = []
    case.conn.set_trace_callback(sql.append)
    try:
        _, direct_data = case.read()
    finally:
        case.conn.set_trace_callback(None)
    assert direct_data["categories"]["delivery"]["unknown_count"] == 1
    # 同一读快照内 plan_context 与 ledger 复用仓储缓存：latest_history_row() 轻量头只查 1 次，
    # 冻结历史段只读 gantt_graph_json 1 次，其余三份大文档列零读取；本版批次头、待料工序与在用底盘批次各读 1 次，首行排程零额外点查。
    assert sum("FROM ScheduleHistory" in s for s in sql) == 2, sql
    assert sum("SELECT gantt_graph_json FROM ScheduleHistory WHERE version =" in s for s in sql) == 1, sql
    assert sum(
        "SELECT version, plan_ref," in s and "FROM ScheduleHistory WHERE version > 0 ORDER BY version DESC LIMIT 1" in s
        for s in sql
    ) == 1, sql
    assert [sum(("FROM " + table + " WHERE version =") in s for s in sql)
            for table in ("ScheduleVersionBatches", "ScheduleDeferredOperations")] == [1, 1], sql
    assert sum(LIVE_VERSION_BATCH_IDS_SQL in s for s in sql) == 1, sql
    assert not any("algorithm_json" in s or "operation_effort_json" in s or "material_policy_json" in s for s in sql), sql
    assert sum("SELECT id AS source_row_id FROM Schedule WHERE version =" in s for s in sql) == 0, sql

    client = api(case)
    listing = client.get(BASE)
    assert listing.status_code == 200, listing.get_json()
    overview = listing.get_json()["data"]["analysis"]["pending"]
    assert (overview["count"], overview["known_count"], overview["basis"]) == (2, 2, "unplanned_unreported_batches")
    response = client.get(BASE + "/analysis", query_string={"section": "material", "size": 10})
    assert response.status_code == 200, response.get_json()
    pending = response.get_json()["data"]["pending"]
    assert sorted(row["batch_id"] for row in pending["items"]) == ["DB2", "DB6"]
