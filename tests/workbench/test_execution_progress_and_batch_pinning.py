"""现场进度命令（预计完工、暂停让机、取消暂停）、报工写口自动结算与批次钉死/解钉的端到端回归测试。"""

from __future__ import annotations

import json
import sqlite3
from contextlib import contextmanager, nullcontext
from datetime import datetime
from io import BytesIO

import pytest
from flask import Blueprint, Flask, g

from core.models.duration import HOUR_US
from core.models.workbench_command import WorkbenchCommandRejected
from core.services.workbench.execution.field_report_files_codec import encode_reports
from core.services.workbench.execution.field_report_files_identity import identity_values
from core.services.workbench.execution.progress import WorkbenchExecutionProgressService
from core.services.workbench.facts.source_revisions import read_source_revisions
from core.services.workbench.outsourcing.commands import WorkbenchOutsourcingCommandService
from core.services.workbench.run.candidate_adoption import WorkbenchRunCandidateAdoptionService
from core.services.workbench.run.preflight import PreflightService
from core.services.workbench.run.worker import WorkbenchRunWorker
from core.shared.local_datetime import datetime_to_us
from data.repositories.operation_execution_progress_repo import OperationExecutionProgressRepository
from tests._support.solve_host_support import SHARED_SOLVE_HOST
from tests.workbench.batch_support import BASE as BATCH_BASE
from tests.workbench.batch_support import assert_error, withdraw_batch
from tests.workbench.execution_ledger_support import NOW, START, LedgerCase, all_rows, publish_official_plan
from tests.workbench.execution_ledger_support import ledger_case as _ledger_case  # noqa: F401
from tests.workbench.field_workspace_support import FieldAPI, success
from tests.workbench.run_candidate_adoption_support import INTENT as CAND_INTENT
from tests.workbench.run_candidate_adoption_support import adopt_public
from tests.workbench.run_candidate_adoption_support import candidate_case as _candidate_case  # noqa: F401
from tests.workbench.run_candidate_adoption_support import service as cand_adoption_service
from tests.workbench.run_jobs_support import run_public
from tests.workbench.run_jobs_support import service as run_svc_factory
from tests.workbench.trial_adoption_support import sync_clocks
from tests.workbench.trial_support import batch_command
from tests.workbench.trial_support import trial_case as trial_case  # noqa: F401
from web import public_token_registry
from web.routes.workbench.batches import register_batch_routes
from web.routes.workbench.execution import register_execution_routes
from web.routes.workbench.field_progress import register_field_progress_routes
from web.routes.workbench.preflight import admit_preflight_input_token, issue_preflight_input_token
from web.routes.workbench.write_context import admit_write_context, issue_write_context
from web.runtime_host import install_wall_clock

EXEC_BASE = "/api/workbench/v1/execution"


def _op_ref(conn, op_id: int) -> str:
    return conn.execute(
        "SELECT ref FROM WorkbenchPlanSourceRefs WHERE active=1 AND source_key=?",
        (str(op_id),),
    ).fetchone()[0]


def _make_client(case: LedgerCase, clock_box):
    app = Flask("execution-progress-and-pinning")
    install_wall_clock(app, lambda: clock_box[0])
    app.config.update(TESTING=True, SECRET_KEY="progress-and-pinning-test")
    bp = Blueprint("workbench_progress_test", __name__)
    register_execution_routes(bp)
    register_field_progress_routes(bp)
    register_batch_routes(bp)
    app.register_blueprint(bp)

    @app.before_request
    def _bind_db():
        g.db = case.conn

    return app.test_client()


def _cmd(client, path: str, payload: dict, key: str):
    return client.post(path, json={"request_key": f"cmd-test-{key}", "input": payload})


def _pauses(conn, op_ref: str):
    return [
        dict(row)
        for row in conn.execute(
            "SELECT pause_ref, operation_ref, paused_at, reason, local_operator, declared_operator, "
            "closed_at, closed_kind, request_key FROM OperationExecutionPauses "
            "WHERE operation_ref=? ORDER BY rowid",
            (op_ref,),
        )
    ]


def _estimate(conn, op_ref: str):
    row = conn.execute(
        "SELECT operation_ref, estimated_finish_at, updated_at, local_operator, declared_operator, request_key "
        "FROM OperationFinishEstimates WHERE operation_ref=?",
        (op_ref,),
    ).fetchone()
    return None if row is None else dict(row)


def _seed_external_op(case: LedgerCase, batch_id: str, op_code: str):
    conn = case.conn
    conn.execute("UPDATE OpTypes SET category='both' WHERE op_type_id='T1'")
    conn.execute(
        "INSERT OR IGNORE INTO Suppliers(supplier_id,name,default_ext_us,status) VALUES ('S1','Sup1',172800000000,'active')"
    )
    conn.execute("INSERT OR IGNORE INTO WorkbenchSupplierOpTypes(supplier_id,op_type_id) VALUES ('S1','T1')")
    conn.execute("INSERT OR IGNORE INTO WorkbenchSupplierProfiles(supplier_id,inactive_reason) VALUES ('S1',NULL)")
    conn.execute("INSERT OR IGNORE INTO Batches(batch_id,part_no,quantity) VALUES (?,'P1',10)", (batch_id,))
    op_id = conn.execute(
        "INSERT INTO BatchOperations(op_code,batch_id,seq,op_type_id,op_type_name,source,supplier_id,ext_us) "
        "VALUES (?,?,1,'T1','Turning','external','S1',172800000000)",
        (op_code, batch_id),
    ).lastrowid
    conn.execute(
        "INSERT INTO BatchExternalContexts(operation_id,part_no,sequence,template_operation_id,"
        "template_status,template_operation_ref,origin,captured_at) VALUES (?,?,?,?,?,?,?,?)",
        (op_id, "P1", 1, 1, "active", "a" * 48, "template_copy", START),
    )
    conn.commit()
    return op_id


def test_finish_estimate_admission_time_bounds_same_value_revision_and_completion_cleanup(ledger_case):
    """预计完工只准在用底盘里的本厂在制工序、无未关闭暂停；早于最后实际结束或当前墙钟被拒；同值重复不写库不推进修订；完工同事务删除。"""
    case, conn = ledger_case, ledger_case.conn
    clock = [NOW]
    client = _make_client(case, clock)
    op_ref = _op_ref(conn, case.op_id)
    est_path = f"{EXEC_BASE}/operations/{op_ref}/finish-estimate"

    # 1. 未开工工序拒绝
    assert_error(
        _cmd(client, est_path, {"estimated_finish_at": "2026-09-10T16:00:00", "declared_operator": "班长"}, "est-unrep-0001"),
        "constraint_conflict",
        409,
    )

    # 2. 外协在制工序拒绝
    ext_op = _seed_external_op(case, "B_EXT", "OP_EXT")
    publish_official_plan(
        conn,
        2,
        [
            {"op_id": case.op_id, "machine_id": "M1", "operator_id": "O1", "start_time": START, "end_time": "2026-09-09T10:00:00"},
            {"op_id": ext_op, "machine_id": None, "operator_id": None, "start_time": START, "end_time": "2026-09-09T10:00:00"},
        ],
    )
    conn.commit()
    case.command("create", case.task(2, ext_op), case.external_values(4))
    ext_ref = _op_ref(conn, ext_op)
    assert_error(
        _cmd(
            client,
            f"{EXEC_BASE}/operations/{ext_ref}/finish-estimate",
            {"estimated_finish_at": "2026-09-10T16:00:00", "declared_operator": "班长"},
            "est-ext-000001",
        ),
        "constraint_conflict",
        409,
    )

    # 3. 本厂报工部分完成（4/10，实际 09-09 08:00~10:00）后测试时间边界
    case.command("create", case.task(2, case.op_id), case.values(4))

    # 早于最后实际结束（09-09 09:30 <= 09-09 10:00）
    err_early = assert_error(
        _cmd(client, est_path, {"estimated_finish_at": "2026-09-09T09:30:00", "declared_operator": "班长"}, "est-early-0001"),
        "invalid_input",
        422,
    )
    assert [item["path"] for item in err_early["error"]["fields"]] == ["estimated_finish_at"]

    # 等于最后实际结束（09-09 10:00）
    assert_error(
        _cmd(client, est_path, {"estimated_finish_at": "2026-09-09T10:00:00", "declared_operator": "班长"}, "est-eq-act-001"),
        "invalid_input",
        422,
    )

    # 晚于实际结束但不晚于当前墙钟（09-10 12:00）
    assert_error(
        _cmd(client, est_path, {"estimated_finish_at": "2026-09-10T12:00:00", "declared_operator": "班长"}, "est-eq-now-001"),
        "invalid_input",
        422,
    )

    # 开放段（10:30 开工未结束）：若墙钟拨回 10:00 场景仍须晚于开放段开始；正常墙钟 12:00 下晚于 12:00 才过
    rev0 = read_source_revisions(conn, ("execution_ledger",))["execution_ledger"]
    saved = _cmd(
        client,
        est_path,
        {"estimated_finish_at": "2026-09-10T16:00:00", "declared_operator": "班长"},
        "est-ok-0000001",
    )
    assert saved.status_code == 200, saved.get_json()
    assert saved.get_json()["result"] == "committed"
    rev1 = read_source_revisions(conn, ("execution_ledger",))["execution_ledger"]
    assert rev1 == rev0 + 1
    first_row = _estimate(conn, op_ref)
    assert first_row is not None and first_row["estimated_finish_at"] == "2026-09-10T16:00:00"

    # 4. 换新 request_key 提交相同预计完工时刻：unchanged、不改 updated_at、不推进 execution_ledger 修订号
    clock[0] = datetime(2026, 9, 10, 12, 30, 0)
    same = _cmd(
        client,
        est_path,
        {"estimated_finish_at": "2026-09-10T16:00:00", "declared_operator": "另一班长"},
        "est-same-00001",
    )
    assert same.status_code == 200, same.get_json()
    assert same.get_json()["result"] == "unchanged"
    assert read_source_revisions(conn, ("execution_ledger",))["execution_ledger"] == rev1
    same_row = _estimate(conn, op_ref)
    assert same_row is not None and same_row["updated_at"] == first_row["updated_at"]

    # 5. 改为新值：committed、推进修订号 +1、updated_at 刷新
    updated = _cmd(
        client,
        est_path,
        {"estimated_finish_at": "2026-09-10T18:00:00", "declared_operator": "班长"},
        "est-upd-000001",
    )
    assert updated.status_code == 200, updated.get_json()
    assert updated.get_json()["result"] == "committed"
    assert read_source_revisions(conn, ("execution_ledger",))["execution_ledger"] == rev1 + 1
    updated_row = _estimate(conn, op_ref)
    assert updated_row is not None
    assert updated_row["estimated_finish_at"] == "2026-09-10T18:00:00"
    assert updated_row["updated_at"] == "2026-09-10T12:30:00"

    # 6. 完工报工同事务删除预计完工行；完工后再填预计完工被拒
    case.command(
        "create",
        case.task(2, case.op_id),
        case.values(
            6,
            actual_start="2026-09-09T11:00:00",
            actual_end="2026-09-09T12:00:00",
            effective_processing_hours=1.0,
        ),
    )
    assert _estimate(conn, op_ref) is None
    assert_error(
        _cmd(client, est_path, {"estimated_finish_at": "2026-09-10T19:00:00", "declared_operator": "班长"}, "est-done-00001"),
        "constraint_conflict",
        409,
    )


def test_pause_cancel_and_pin_mutual_exclusion_and_atomic_estimate_removal(ledger_case):
    """钉死批次登记暂停被拒；有未关闭暂停的批次钉死（单批与批量）被拒；暂停同事务删预计完工；取消暂停关闭为 cancelled。"""
    case, conn = ledger_case, ledger_case.conn
    conn.execute("INSERT INTO Batches(batch_id,part_no,quantity) VALUES ('B2','P1',10)")
    op2 = case.op("OP2", batch="B2")
    conn.commit()
    case.plan(2, [case.op_id, op2])

    clock = [datetime(2026, 9, 9, 12, 0, 0)]
    client = _make_client(case, clock)
    op1_ref = _op_ref(conn, case.op_id)
    b1_ref = case.ref("batch", "B1")
    b2_ref = case.ref("batch", "B2")

    # B1 报工进入在制
    case.command("create", case.task(2, case.op_id), case.values(4))

    # 1. 钉死 B1 后登记暂停被拒，文案精确
    pin_resp = _cmd(client, f"{BATCH_BASE}/{b1_ref}/pin", {"pinned": True}, "pin-b1-0000001")
    assert pin_resp.status_code == 200 and pin_resp.get_json()["result"] == "committed"
    rejected_pause = assert_error(
        _cmd(
            client,
            f"{EXEC_BASE}/operations/{op1_ref}/pause",
            {"reason": "让急单插队", "declared_operator": "调度员"},
            "pause-pinned-01",
        ),
        "constraint_conflict",
        409,
    )
    assert rejected_pause["error"]["message"] == "这批已钉死，请先解除钉死再登记暂停。"
    assert _pauses(conn, op1_ref) == []

    # 2. 解钉 B1 → 先填预计完工 → 再登记暂停：同事务插入暂停并删除预计完工
    unpin_resp = _cmd(client, f"{BATCH_BASE}/{b1_ref}/pin", {"pinned": False}, "unpin-b1-00001")
    assert unpin_resp.status_code == 200 and unpin_resp.get_json()["result"] == "committed"
    est_resp = _cmd(
        client,
        f"{EXEC_BASE}/operations/{op1_ref}/finish-estimate",
        {"estimated_finish_at": "2026-09-09T16:00:00", "declared_operator": "班长"},
        "est-before-p01",
    )
    assert est_resp.status_code == 200 and _estimate(conn, op1_ref) is not None

    pause_resp = _cmd(
        client,
        f"{EXEC_BASE}/operations/{op1_ref}/pause",
        {"reason": "让急单插队", "declared_operator": "调度员"},
        "pause-b1-00001",
    )
    assert pause_resp.status_code == 200, pause_resp.get_json()
    assert _estimate(conn, op1_ref) is None
    pauses = _pauses(conn, op1_ref)
    assert len(pauses) == 1 and pauses[0]["closed_kind"] is None and pauses[0]["paused_at"] == "2026-09-09T12:00:00"

    # 3. 未关闭暂停期间：不能填预计完工、不能重复暂停、单批钉死被拒、批量钉死整批回滚（B2 也不被钉）
    assert_error(
        _cmd(
            client,
            f"{EXEC_BASE}/operations/{op1_ref}/finish-estimate",
            {"estimated_finish_at": "2026-09-09T17:00:00", "declared_operator": "班长"},
            "est-while-p001",
        ),
        "constraint_conflict",
        409,
    )
    assert_error(
        _cmd(
            client,
            f"{EXEC_BASE}/operations/{op1_ref}/pause",
            {"reason": "再次暂停", "declared_operator": "调度员"},
            "pause-dup-0001",
        ),
        "constraint_conflict",
        409,
    )
    assert_error(
        _cmd(client, f"{BATCH_BASE}/{b1_ref}/pin", {"pinned": True}, "pin-paused-001"),
        "constraint_conflict",
        409,
    )
    assert_error(
        _cmd(client, f"{BATCH_BASE}/bulk-pin", {"refs": [b1_ref, b2_ref], "pinned": True}, "bulk-pin-p-001"),
        "constraint_conflict",
        409,
    )
    assert [
        tuple(row)
        for row in conn.execute("SELECT batch_id, pinned FROM Batches WHERE batch_id IN ('B1','B2') ORDER BY batch_id")
    ] == [
        ("B1", 0),
        ("B2", 0),
    ]

    # 4. 取消暂停（误登记）绑定 pause_ref 关闭为 cancelled；之后可再次填预计完工、也可钉死
    clock[0] = datetime(2026, 9, 9, 12, 15, 0)
    p1_ref = pause_resp.get_json()["data"]["pause_ref"]
    cancel_resp = _cmd(client, f"{EXEC_BASE}/operations/{op1_ref}/pause/cancel", {"pause_ref": p1_ref}, "cancel-p1-0001")
    assert cancel_resp.status_code == 200, cancel_resp.get_json()
    pauses = _pauses(conn, op1_ref)
    assert pauses[0]["closed_kind"] == "cancelled" and pauses[0]["closed_at"] == "2026-09-09T12:15:00"

    assert_error(
        _cmd(client, f"{EXEC_BASE}/operations/{op1_ref}/pause/cancel", {"pause_ref": p1_ref}, "cancel-p1-0002"),
        "stale_write",
        409,
    )
    pin_after = _cmd(client, f"{BATCH_BASE}/{b1_ref}/pin", {"pinned": True}, "pin-after-c001")
    assert pin_after.status_code == 200 and pin_after.get_json()["result"] == "committed"


def test_settle_operation_pauses_all_report_mutation_cases(ledger_case):
    """裁决单 T1 测试第 8 条全覆盖：复工关闭、补录暂停前不关、改备注不关、补齐关闭、更正/撤销恢复、二次暂停不恢复旧暂停、复工完工记 completed。"""
    case, conn = ledger_case, ledger_case.conn
    op_ref = _op_ref(conn, case.op_id)
    task_ref = case.task(1, case.op_id)
    clock = [datetime(2026, 9, 9, 12, 0, 0)]
    progress = WorkbenchExecutionProgressService(conn, clock=lambda: clock[0], actor_provider=lambda: "local-os-user")

    # 08:00~09:00 报工 2 件，12:00 登记暂停 P1
    r1 = case.command(
        "create",
        task_ref,
        case.values(2, actual_start="2026-09-09T08:00:00", actual_end="2026-09-09T09:00:00", effective_processing_hours=1.0),
    )["data"]["rows"][0]
    p1 = progress.register_pause(
        op_ref, {"reason": "换急单", "declared_operator": "班长"}, request_key="settle-pause-p1-0001"
    )["data"]

    # 1. 补录暂停前班次（09:00~10:00 < 12:00）不关闭 P1
    case.command(
        "create",
        task_ref,
        case.values(2, actual_start="2026-09-09T09:00:00", actual_end="2026-09-09T10:00:00", effective_processing_hours=1.0),
    )
    assert _pauses(conn, op_ref)[0]["closed_kind"] is None

    # 2. 只改备注不关闭 P1
    r1_proj = case.report_projection(r1["report_ref"])
    case.command(
        "correct",
        r1["report_ref"],
        {
            "original_revision_ref": r1_proj.revision_ref,
            "remark": "仅补充说明",
            "reason": "补写备注",
            "declared_operator": "班长",
        },
    )
    assert _pauses(conn, op_ref)[0]["closed_kind"] is None

    # 3. 补齐触发关闭：先建一条不带开工时间的报工（不关），再补齐 actual_start=12:00（>= paused_at）关闭为 resumed
    r_supp = case.command(
        "create",
        task_ref,
        {"actual_machine_ref": case.ref("machine", "M1"), "declared_operator": "班长"},
    )["data"]["rows"][0]
    assert _pauses(conn, op_ref)[0]["closed_kind"] is None
    r_supp_proj = case.report_projection(r_supp["report_ref"])
    case.command(
        "supplement",
        r_supp["report_ref"],
        {
            "original_revision_ref": r_supp_proj.revision_ref,
            "actual_start": "2026-09-09T12:00:00",
            "actual_end": "2026-09-09T13:00:00",
            "completed_quantity": 2,
            "effective_processing_hours": 1.0,
            "actual_operator_ref": case.ref("operator", "O1"),
            "declared_operator": "班长",
        },
    )
    assert _pauses(conn, op_ref)[0]["closed_kind"] == "resumed"

    # 4. 更正唯一复工报工的 actual_start 回到暂停前（10:00~11:00 < 12:00）→ 恢复 P1 为未关闭
    r_supp_proj = case.report_projection(r_supp["report_ref"])
    case.command(
        "correct",
        r_supp["report_ref"],
        {
            "original_revision_ref": r_supp_proj.revision_ref,
            "actual_start": "2026-09-09T10:00:00",
            "actual_end": "2026-09-09T11:00:00",
            "reason": "时间录错更正",
            "declared_operator": "班长",
        },
    )
    p1_row = _pauses(conn, op_ref)[0]
    assert p1_row["pause_ref"] == p1["pause_ref"] and p1_row["closed_kind"] is None and p1_row["closed_at"] is None

    # 5. 新建复工报工 R2（13:00~14:00）关闭 P1 为 resumed；撤销唯一复工报工 R2 → 恢复 P1 为未关闭
    r2 = case.command(
        "create",
        task_ref,
        case.values(1, actual_start="2026-09-09T13:00:00", actual_end="2026-09-09T14:00:00", effective_processing_hours=1.0),
    )["data"]["rows"][0]
    assert _pauses(conn, op_ref)[0]["closed_kind"] == "resumed"

    r2_proj = case.report_projection(r2["report_ref"])
    case.command(
        "report_void",
        r2["report_ref"],
        {"original_revision_ref": r2_proj.revision_ref, "reason": "误报撤销", "declared_operator": "班长"},
    )
    p1_row = _pauses(conn, op_ref)[0]
    assert p1_row["closed_kind"] is None and p1_row["closed_at"] is None

    # 6. 再次复工 R3（13:00~14:00）关闭 P1 → 15:00 登记第二次暂停 P2 → 撤销 R3 时不恢复 P1！
    r3 = case.command(
        "create",
        task_ref,
        case.values(1, actual_start="2026-09-09T13:00:00", actual_end="2026-09-09T14:00:00", effective_processing_hours=1.0),
    )["data"]["rows"][0]
    assert _pauses(conn, op_ref)[0]["closed_kind"] == "resumed"
    clock[0] = datetime(2026, 9, 9, 15, 0, 0)
    p2 = progress.register_pause(
        op_ref, {"reason": "第二次让机", "declared_operator": "班长"}, request_key="settle-pause-p2-0001"
    )["data"]

    r3_proj = case.report_projection(r3["report_ref"])
    case.command(
        "report_void",
        r3["report_ref"],
        {"original_revision_ref": r3_proj.revision_ref, "reason": "撤销第一次复工", "declared_operator": "班长"},
    )
    pauses = _pauses(conn, op_ref)
    assert len(pauses) == 2
    assert pauses[0]["pause_ref"] == p1["pause_ref"] and pauses[0]["closed_kind"] == "resumed"
    assert pauses[1]["pause_ref"] == p2["pause_ref"] and pauses[1]["closed_kind"] is None

    # 7. 复工报工直接完工（剩余 4 件，16:00~18:00 >= 15:00）→ P2 关闭为 completed
    case.command(
        "create",
        task_ref,
        case.values(4, actual_start="2026-09-09T16:00:00", actual_end="2026-09-09T18:00:00", effective_processing_hours=2.0),
    )
    pauses = _pauses(conn, op_ref)
    assert pauses[1]["pause_ref"] == p2["pause_ref"] and pauses[1]["closed_kind"] == "completed"


def test_excel_import_and_outsourcing_sync_report_settle_pauses_and_estimates(ledger_case):
    """Excel 批导写入触发暂停关闭与完工删预计完工；外协回厂同步报工经共用提交正常落库。"""
    case, conn = ledger_case, ledger_case.conn
    ext_op = _seed_external_op(case, "B_EXT", "OP_EXT")
    conn.execute("INSERT INTO Batches(batch_id,part_no,quantity) VALUES ('B2','P1',10)")
    op2 = case.op("OP2", batch="B2")
    conn.commit()
    publish_official_plan(
        conn,
        2,
        [
            {"op_id": case.op_id, "machine_id": "M1", "operator_id": "O1", "start_time": START, "end_time": "2026-09-09T10:00:00"},
            {"op_id": op2, "machine_id": "M1", "operator_id": "O1", "start_time": "2026-09-09T10:00:00", "end_time": "2026-09-09T12:00:00"},
            {"op_id": ext_op, "machine_id": None, "operator_id": None, "start_time": START, "end_time": "2026-09-09T10:00:00"},
        ],
    )
    conn.commit()

    clock = [datetime(2026, 9, 10, 12, 0, 0)]
    client = _make_client(case, clock)
    op1_ref = _op_ref(conn, case.op_id)
    op2_ref = _op_ref(conn, op2)
    t1_ref = case.task(2, case.op_id)
    t2_ref = case.task(2, op2)

    # op1 暂停在 2026-09-09T12:00:00；op2 填预计完工
    case.command("create", t1_ref, case.values(4, actual_start="2026-09-09T08:00:00", actual_end="2026-09-09T09:00:00", effective_processing_hours=1.0))
    case.command("create", t2_ref, case.values(4, actual_start="2026-09-09T09:00:00", actual_end="2026-09-09T10:00:00", effective_processing_hours=1.0))
    WorkbenchExecutionProgressService(
        conn, clock=lambda: datetime(2026, 9, 9, 12, 0, 0), actor_provider=lambda: "local-os-user"
    ).register_pause(op1_ref, {"reason": "让急单", "declared_operator": "班长"}, request_key="excel-pause-000001")
    WorkbenchExecutionProgressService(
        conn, clock=lambda: NOW, actor_provider=lambda: "local-os-user"
    ).set_finish_estimate(op2_ref, {"estimated_finish_at": "2026-09-10T18:00:00", "declared_operator": "班长"}, request_key="excel-estimate-0001")

    # 构造 Excel：op1 复工 2 件（13:00~14:00 >= 12:00），op2 完工剩余 6 件（14:00~15:00）
    rows = [
        {
            "report_no": "BG-IMP-0001",
            "batch_id": "B1",
            "operation_label": "1 Turning",
            "completed_quantity": 2,
            "actual_start": "2026-09-09 13:00:00",
            "actual_end": "2026-09-09 14:00:00",
            "effective_processing_hours": 1.0,
            "machine_label": "M1",
            "operator_label": "O1",
            "remark": "Excel复工",
            **identity_values({"task_ref": t1_ref, "operation_ref": op1_ref, "piece_id": None}),
            "planned_machine_label": "M1",
            "planned_operator_label": "O1",
        },
        {
            "report_no": "BG-IMP-0002",
            "batch_id": "B2",
            "operation_label": "1 Turning",
            "completed_quantity": 6,
            "actual_start": "2026-09-09 14:00:00",
            "actual_end": "2026-09-09 15:00:00",
            "effective_processing_hours": 1.0,
            "machine_label": "M1",
            "operator_label": "O1",
            "remark": "Excel完工",
            **identity_values({"task_ref": t2_ref, "operation_ref": op2_ref, "piece_id": None}),
            "planned_machine_label": "M1",
            "planned_operator_label": "O1",
        },
    ]
    workbook_bytes = encode_reports(rows, summaries=(), metadata=())
    prev = client.post(
        f"{EXEC_BASE}/files/preview",
        data={"file": (BytesIO(workbook_bytes), "reports.xlsx")},
        content_type="multipart/form-data",
    )
    assert prev.status_code == 200, prev.get_json()
    prev_data = prev.get_json()["data"]
    assert prev_data["can_confirm"] is True, prev_data
    conf = client.post(
        f"{EXEC_BASE}/files/confirm",
        json={
            "request_key": "excel-import-confirm-01",
            "write_token": prev_data["write_context"]["write_token"],
            "input": {"preview_ref": prev_data["preview_ref"]},
        },
    )
    assert conf.status_code == 200, conf.get_json()
    assert _pauses(conn, op1_ref)[0]["closed_kind"] == "resumed"
    assert _estimate(conn, op2_ref) is None

    # 外协回厂同步报工经共用 commit_prepared_reports 提交
    out_svc = WorkbenchOutsourcingCommandService(
        conn, clock=lambda: NOW, actor_provider=lambda: "local-os-user", context_factory=issue_write_context
    )
    ext_ref = _op_ref(conn, ext_op)
    out_payload = {
        "target": {
            "kind": "single",
            "batch_ref": case.ref("batch", "B_EXT"),
            "supplier_ref": case.ref("supplier", "S1"),
            "operation_refs": [ext_ref],
        },
        "sent": "2026-09-09T08:00:00",
        "planned": "2026-09-10T08:00:00",
        "arrival_quantity": 10,
        "arrival_at": "2026-09-10T09:00:00",
        "sync_production_report": True,
        "declared_operator": "外协员",
    }
    from web.routes.workbench.write_context import admit_write_context

    with client.application.app_context():
        out_prev = out_svc.preview(out_payload, now=NOW)
        out_res = out_svc.execute(
            out_payload,
            request_key="out-sync-settle-0001",
            admit_context=lambda subj, act: admit_write_context(out_prev["write_context"]["write_token"], subj, act),
        )
    assert out_res["result"] == "committed" and len(out_res["data"]["production_reports"]) == 1


def test_batch_pin_and_bulk_pin_active_chassis_and_only_writes_pinned(ledger_case):
    """不在正式计划里的批次钉死被拒；钉死/解钉只写 Batches.pinned 不动 updated_at；重复提交不推进 batches 修订；批量与单批共口径。"""
    case, conn = ledger_case, ledger_case.conn
    conn.execute("INSERT INTO Batches(batch_id,part_no,quantity) VALUES ('B_UNSCHED','P1',5),('B2','P1',5)")
    op2 = case.op("OP2", batch="B2")
    conn.commit()
    case.plan(2, [case.op_id, op2])

    clock = [NOW]
    client = _make_client(case, clock)
    b1_ref = case.ref("batch", "B1")
    b2_ref = case.ref("batch", "B2")
    unsched_ref = case.ref("batch", "B_UNSCHED")

    # 1. 不在正式计划里的批次钉死被拒（单批与批量）
    assert_error(_cmd(client, f"{BATCH_BASE}/{unsched_ref}/pin", {"pinned": True}, "pin-unsched-01"), "constraint_conflict", 409)
    assert_error(
        _cmd(client, f"{BATCH_BASE}/bulk-pin", {"refs": [b1_ref, unsched_ref], "pinned": True}, "bulk-unsched-01"),
        "constraint_conflict",
        409,
    )
    assert conn.execute("SELECT pinned FROM Batches WHERE batch_id='B1'").fetchone()[0] == 0

    # 2. 批量钉死只写 pinned，不改 updated_at
    conn.execute("UPDATE Batches SET updated_at='2026-01-01 00:00:00' WHERE batch_id IN ('B1','B2')")
    conn.commit()
    rev0 = read_source_revisions(conn, ("batches",))["batches"]
    bulk_on = _cmd(client, f"{BATCH_BASE}/bulk-pin", {"refs": [b1_ref, b2_ref], "pinned": True}, "bulk-pin-on-01")
    assert bulk_on.status_code == 200, bulk_on.get_json()
    assert bulk_on.get_json()["result"] == "committed"
    assert read_source_revisions(conn, ("batches",))["batches"] > rev0
    assert [
        tuple(row)
        for row in conn.execute(
            "SELECT batch_id, pinned, updated_at FROM Batches WHERE batch_id IN ('B1','B2') ORDER BY batch_id"
        )
    ] == [("B1", 1, "2026-01-01 00:00:00"), ("B2", 1, "2026-01-01 00:00:00")]

    # 3. 重复钉死返回 unchanged，不推进 batches 修订号
    rev1 = read_source_revisions(conn, ("batches",))["batches"]
    repeat_on = _cmd(client, f"{BATCH_BASE}/{b1_ref}/pin", {"pinned": True}, "pin-b1-again-1")
    assert repeat_on.status_code == 200 and repeat_on.get_json()["result"] == "unchanged"
    assert read_source_revisions(conn, ("batches",))["batches"] == rev1

    # 4. 撤出 B2 后：不可再钉死 B2，但可对已撤出且仍带 pinned=1 的 B2 解钉
    withdraw_batch(conn, "B2")
    unpin_withdrawn = _cmd(client, f"{BATCH_BASE}/{b2_ref}/pin", {"pinned": False}, "unpin-wd-00001")
    assert unpin_withdrawn.status_code == 200 and unpin_withdrawn.get_json()["result"] == "committed"
    assert conn.execute("SELECT pinned FROM Batches WHERE batch_id='B2'").fetchone()[0] == 0
    assert_error(_cmd(client, f"{BATCH_BASE}/{b2_ref}/pin", {"pinned": True}, "pin-wd-0000001"), "constraint_conflict", 409)


def test_idempotent_replay_and_request_key_conflict_for_progress_and_pin_routes(ledger_case):
    """同 request_key 重放返回同一回执；同 request_key 换载荷报 request_key_conflict。"""
    case, conn = ledger_case, ledger_case.conn
    case.command("create", case.task(1, case.op_id), case.values(4))
    clock = [NOW]
    client = _make_client(case, clock)
    op_ref = _op_ref(conn, case.op_id)
    b1_ref = case.ref("batch", "B1")

    # 1. 预计完工重放 + 冲突
    est_url = f"{EXEC_BASE}/operations/{op_ref}/finish-estimate"
    est_payload = {"estimated_finish_at": "2026-09-10T16:00:00", "declared_operator": "班长"}
    first = _cmd(client, est_url, est_payload, "idem-est-00001").get_json()
    replay = _cmd(client, est_url, est_payload, "idem-est-00001").get_json()
    assert replay["replayed"] is True and replay["receipt_ref"] == first["receipt_ref"] and replay["data"] == first["data"]
    assert_error(
        _cmd(client, est_url, {"estimated_finish_at": "2026-09-10T17:00:00", "declared_operator": "班长"}, "idem-est-00001"),
        "request_key_conflict",
        409,
    )

    # 2. 暂停重放 + 取消暂停重放
    pause_url = f"{EXEC_BASE}/operations/{op_ref}/pause"
    pause_payload = {"reason": "让急单", "declared_operator": "调度员"}
    p_first = _cmd(client, pause_url, pause_payload, "idem-pause-001").get_json()
    p_replay = _cmd(client, pause_url, pause_payload, "idem-pause-001").get_json()
    assert p_replay["replayed"] is True and p_replay["receipt_ref"] == p_first["receipt_ref"]

    cancel_url = f"{EXEC_BASE}/operations/{op_ref}/pause/cancel"
    p_ref = p_first["data"]["pause_ref"]
    c_first = _cmd(client, cancel_url, {"pause_ref": p_ref}, "idem-cancel-01").get_json()
    c_replay = _cmd(client, cancel_url, {"pause_ref": p_ref}, "idem-cancel-01").get_json()
    assert c_replay["replayed"] is True and c_replay["receipt_ref"] == c_first["receipt_ref"]
    assert_error(_cmd(client, cancel_url, {"pause_ref": "a" * 48}, "idem-cancel-01"), "request_key_conflict", 409)
    assert_error(_cmd(client, cancel_url, {}, "cancel-empty-01"), "invalid_input", 400)
    assert_error(_cmd(client, cancel_url, {"pause_ref": p_ref, "extra": 1}, "cancel-extra-1"), "invalid_input", 400)

    # 3. 钉死重放 + 冲突
    pin_url = f"{BATCH_BASE}/{b1_ref}/pin"
    pin_first = _cmd(client, pin_url, {"pinned": True}, "idem-pin-00001").get_json()
    pin_replay = _cmd(client, pin_url, {"pinned": True}, "idem-pin-00001").get_json()
    assert pin_replay["replayed"] is True and pin_replay["receipt_ref"] == pin_first["receipt_ref"]
    assert_error(_cmd(client, pin_url, {"pinned": False}, "idem-pin-00001"), "request_key_conflict", 409)

    # 4. 仓储批量读接口一次交出最近暂停、有效暂停集合与预计完工
    repo = OperationExecutionProgressRepository(conn)
    batch = repo.execution_progress([op_ref])
    assert batch.latest_pauses[op_ref]["pause_ref"] == p_ref
    assert batch.latest_pauses[op_ref]["closed_kind"] == "cancelled"
    assert op_ref not in batch.effective_paused
    assert batch.finish_estimates == {}

    # 5. 误登记已取消的暂停不会因撤销报工被误恢复
    r_after_cancel = case.command(
        "create",
        case.task(1, case.op_id),
        case.values(1, actual_start="2026-09-09T13:00:00", actual_end="2026-09-09T14:00:00", effective_processing_hours=1.0),
    )["data"]["rows"][0]
    r_proj = case.report_projection(r_after_cancel["report_ref"])
    case.command(
        "report_void",
        r_after_cancel["report_ref"],
        {"original_revision_ref": r_proj.revision_ref, "reason": "误报", "declared_operator": "班长"},
    )
    assert _pauses(conn, op_ref)[0]["closed_kind"] == "cancelled"


def test_open_segment_started_op_withdrawn_and_input_validation_boundaries(ledger_case):
    """开放段开工（started）支持预计完工与暂停；已撤出工序不可登记；非法载荷与不存在编号返回准确错误码。"""
    case, conn = ledger_case, ledger_case.conn
    conn.execute("INSERT INTO Batches(batch_id,part_no,quantity) VALUES ('B_WD','P1',5)")
    op_wd = case.op("OP_WD", batch="B_WD")
    conn.commit()
    case.plan(2, [case.op_id, op_wd])

    clock = [datetime(2026, 9, 9, 11, 0, 0)]
    client = _make_client(case, clock)
    op_ref = _op_ref(conn, case.op_id)
    wd_ref = _op_ref(conn, op_wd)

    # 仅报开工未结束（started 开放段，actual_start=11:00, actual_end=None）
    case.command(
        "create",
        case.task(2, case.op_id),
        {
            "actual_start": "2026-09-09T11:00:00",
            "actual_machine_ref": case.ref("machine", "M1"),
            "actual_operator_ref": case.ref("operator", "O1"),
            "declared_operator": "班长",
        },
    )
    est_url = f"{EXEC_BASE}/operations/{op_ref}/finish-estimate"
    assert_error(
        _cmd(client, est_url, {"estimated_finish_at": "2026-09-09T11:00:00", "declared_operator": "班长"}, "open-eq-000001"),
        "invalid_input",
        422,
    )
    ok_open = _cmd(
        client, est_url, {"estimated_finish_at": "2026-09-09T15:00:00", "declared_operator": "班长"}, "open-ok-000001"
    )
    assert ok_open.status_code == 200 and ok_open.get_json()["result"] == "committed"

    # 撤出 B_WD 后拒绝预计完工与暂停
    withdraw_batch(conn, "B_WD")
    assert_error(
        _cmd(
            client,
            f"{EXEC_BASE}/operations/{wd_ref}/pause",
            {"reason": "测试", "declared_operator": "班长"},
            "wd-pause-00001",
        ),
        "plan_not_writable",
        409,
    )

    # 404 不存在编号与 400/422 准入边界
    missing = "f" * 48
    assert_error(
        _cmd(
            client,
            f"{EXEC_BASE}/operations/{missing}/pause",
            {"reason": "让机", "declared_operator": "班长"},
            "miss-op-000001",
        ),
        "entity_not_found",
        404,
    )
    assert_error(
        _cmd(client, f"{BATCH_BASE}/{missing}/pin", {"pinned": True}, "miss-b-0000001"),
        "entity_not_found",
        404,
    )
    b1_ref = case.ref("batch", "B1")
    assert_error(
        _cmd(client, f"{BATCH_BASE}/{b1_ref}/pin", {"pinned": 1}, "bad-bool-00001"),
        "invalid_input",
        422,
    )
    assert_error(
        _cmd(client, f"{BATCH_BASE}/bulk-pin", {"refs": [b1_ref, b1_ref], "pinned": True}, "dup-refs-00001"),
        "invalid_input",
        400,
    )
    assert_error(
        _cmd(client, f"{EXEC_BASE}/operations/{op_ref}/pause", {"reason": "   ", "declared_operator": "班长"}, "blank-rsn-0001"),
        "invalid_input",
        422,
    )
    assert_error(
        _cmd(client, est_url, {"estimated_finish_at": "２０２６-09-09T15:00:00", "declared_operator": "班长"}, "bad-dt-0000001"),
        "invalid_input",
        422,
    )


def test_cancel_pause_binds_pause_ref_blocks_stale_p1_against_p2_and_allows_unreported_open_pause(ledger_case):
    """① 旧页持 P1 取消遇 P2 返回 409 且 P2 仍在，同键重放返回首次 200 回执；④ 唯一报工撤销后形成 unreported + open_pause 仍可正常取消。"""
    case, conn = ledger_case, ledger_case.conn
    clock = [datetime(2026, 9, 9, 12, 0, 0)]
    client = _make_client(case, clock)
    op_ref = _op_ref(conn, case.op_id)
    task_ref = case.task(1, case.op_id)
    pause_url = f"{EXEC_BASE}/operations/{op_ref}/pause"
    cancel_url = f"{EXEC_BASE}/operations/{op_ref}/pause/cancel"

    # 1. 报工 R1，登记暂停 P1
    r1 = case.command(
        "create",
        task_ref,
        case.values(2, actual_start="2026-09-09T08:00:00", actual_end="2026-09-09T09:00:00", effective_processing_hours=1.0),
    )["data"]["rows"][0]
    p1_ref = _cmd(client, pause_url, {"reason": "第一次让机", "declared_operator": "调度员"}, "p1-bind-00001").get_json()["data"]["pause_ref"]

    # 2. 复工 R2 自动关闭 P1，再登记第二次暂停 P2
    r2 = case.command(
        "create",
        task_ref,
        case.values(2, actual_start="2026-09-09T13:00:00", actual_end="2026-09-09T14:00:00", effective_processing_hours=1.0),
    )["data"]["rows"][0]
    clock[0] = datetime(2026, 9, 9, 15, 0, 0)
    p2_ref = _cmd(client, pause_url, {"reason": "第二次让机", "declared_operator": "调度员"}, "p2-bind-00001").get_json()["data"]["pause_ref"]

    # 旧页持 P1 发起取消：拒绝 409 stale_write，P2 仍保持未关闭
    assert_error(_cmd(client, cancel_url, {"pause_ref": p1_ref}, "stale-cancel-p1"), "stale_write", 409)
    pauses = _pauses(conn, op_ref)
    assert len(pauses) == 2
    assert pauses[0]["pause_ref"] == p1_ref and pauses[0]["closed_kind"] == "resumed"
    assert pauses[1]["pause_ref"] == p2_ref and pauses[1]["closed_kind"] is None

    # 持真实 P2 取消成功，且同键重放返回首次 200 回执；同时核对“最近一笔 cancelled + 历史曾有有效暂停”并存
    clock[0] = datetime(2026, 9, 9, 15, 10, 0)
    c2_first = _cmd(client, cancel_url, {"pause_ref": p2_ref}, "cancel-p2-0001")
    assert c2_first.status_code == 200, c2_first.get_json()
    c2_first_json = c2_first.get_json()
    c2_replay = _cmd(client, cancel_url, {"pause_ref": p2_ref}, "cancel-p2-0001").get_json()
    assert c2_replay["replayed"] is True and c2_replay["receipt_ref"] == c2_first_json["receipt_ref"]
    assert c2_replay["data"] == c2_first_json["data"]

    repo = OperationExecutionProgressRepository(conn)
    progress_batch = repo.execution_progress([op_ref])
    assert progress_batch.latest_pauses[op_ref]["pause_ref"] == p2_ref
    assert progress_batch.latest_pauses[op_ref]["closed_kind"] == "cancelled"
    assert op_ref in progress_batch.effective_paused

    # 3. 撤销 R2（因最新暂停 P2 是 cancelled，不恢复 P1），再新登记暂停 P3，然后撤销唯一报工 R1 形成 unreported + open_pause
    r2_proj = case.report_projection(r2["report_ref"])
    case.command("report_void", r2["report_ref"], {"original_revision_ref": r2_proj.revision_ref, "reason": "撤销R2", "declared_operator": "班长"})
    clock[0] = datetime(2026, 9, 9, 16, 0, 0)
    p3_ref = _cmd(client, pause_url, {"reason": "第三次让机", "declared_operator": "调度员"}, "p3-unrep-0001").get_json()["data"]["pause_ref"]

    r1_proj = case.report_projection(r1["report_ref"])
    void_r1_prev = client.post(
        f"{EXEC_BASE}/reports/{r1['report_ref']}/void-preview",
        json={"input": {"original_revision_ref": r1_proj.revision_ref, "reason": "撤销唯一报工", "declared_operator": "班长"}},
    )
    assert void_r1_prev.status_code == 200, void_r1_prev.get_json()
    void_r1_data = void_r1_prev.get_json()["data"]
    assert void_r1_data["after"]["execution_state"] == "unreported"
    assert void_r1_data["after"]["open_pause"]["pause_ref"] == p3_ref

    void_r1_ok = client.post(
        f"{EXEC_BASE}/reports/{r1['report_ref']}/void",
        json={
            "request_key": "void-r1-unrep-01",
            "write_token": void_r1_data["write_context"]["write_token"],
            "input": {"original_revision_ref": r1_proj.revision_ref, "reason": "撤销唯一报工", "declared_operator": "班长"},
        },
    )
    assert void_r1_ok.status_code == 200, void_r1_ok.get_json()
    assert case.task_projection(task_ref).execution_state == "unreported"
    assert case.task_projection(task_ref).open_pause.pause_ref == p3_ref

    # unreported + open_pause 时仍可正常取消 P3
    clock[0] = datetime(2026, 9, 9, 16, 20, 0)
    cancel_p3 = _cmd(client, cancel_url, {"pause_ref": p3_ref}, "cancel-p3-0001")
    assert cancel_p3.status_code == 200, cancel_p3.get_json()
    assert cancel_p3.get_json()["data"]["closed_kind"] == "cancelled"
    assert case.task_projection(task_ref).open_pause is None


def test_void_preview_and_confirm_share_pause_settlement_and_reject_reopen_when_pinned(ledger_case):
    """②③ 撤销预览与确认共用同一 PauseSettlement；复工后钉死（含 ETA）拒绝撤销与更正且零残留；解钉后恢复 P1 并清 ETA；预览后变更状态核票拒 409 stale_write。"""
    case, conn = ledger_case, ledger_case.conn
    clock = [datetime(2026, 9, 9, 12, 0, 0)]
    client = _make_client(case, clock)
    op_ref = _op_ref(conn, case.op_id)
    task_ref = case.task(1, case.op_id)
    b1_ref = case.ref("batch", "B1")

    # 1. R1(08:00~09:00) -> 12:00 暂停 P1 -> R2(13:00~14:00) 复工关 P1 -> 填 ETA=18:00 -> 钉死 B1
    case.command(
        "create",
        task_ref,
        case.values(2, actual_start="2026-09-09T08:00:00", actual_end="2026-09-09T09:00:00", effective_processing_hours=1.0),
    )
    p1_ref = _cmd(
        client, f"{EXEC_BASE}/operations/{op_ref}/pause", {"reason": "换急单", "declared_operator": "调度员"}, "pin-reopen-p1"
    ).get_json()["data"]["pause_ref"]
    r2 = case.command(
        "create",
        task_ref,
        case.values(2, actual_start="2026-09-09T13:00:00", actual_end="2026-09-09T14:00:00", effective_processing_hours=1.0),
    )["data"]["rows"][0]
    clock[0] = datetime(2026, 9, 9, 14, 30, 0)
    est_ok = _cmd(
        client,
        f"{EXEC_BASE}/operations/{op_ref}/finish-estimate",
        {"estimated_finish_at": "2026-09-09T18:00:00", "declared_operator": "班长"},
        "pin-reopen-eta1",
    )
    assert est_ok.status_code == 200
    pin_ok = _cmd(client, f"{BATCH_BASE}/{b1_ref}/pin", {"pinned": True}, "pin-reopen-b1")
    assert pin_ok.status_code == 200

    # 2. 钉死状态下：void-preview 拒绝、直接 void 拒绝、单笔更正把 actual_start 改回暂停前也拒绝，且报工/暂停/ETA/钉死原样未改
    expected_msg = "撤销或更正这笔报工后该工序将恢复暂停让机，但所在批次已钉死；请先解除批次钉死后再操作。"
    r2_proj = case.report_projection(r2["report_ref"])
    void_payload = {"original_revision_ref": r2_proj.revision_ref, "reason": "误报复工", "declared_operator": "班长"}
    prev_rejected = assert_error(
        client.post(f"{EXEC_BASE}/reports/{r2['report_ref']}/void-preview", json={"input": void_payload}),
        "constraint_conflict",
        409,
    )
    assert prev_rejected["error"]["message"] == expected_msg

    import pytest

    from core.models.workbench_command import WorkbenchCommandRejected

    with pytest.raises(WorkbenchCommandRejected) as corr_exc:
        case.command(
            "correct",
            r2["report_ref"],
            {
                "original_revision_ref": r2_proj.revision_ref,
                "actual_start": "2026-09-09T10:00:00",
                "actual_end": "2026-09-09T11:00:00",
                "reason": "改回暂停前",
                "declared_operator": "班长",
            },
        )
    assert (corr_exc.value.code, corr_exc.value.status, str(corr_exc.value)) == ("constraint_conflict", 409, expected_msg)

    # 事务零残留核对
    assert case.report_projection(r2["report_ref"]).revision_ref == r2_proj.revision_ref
    assert _pauses(conn, op_ref)[0]["closed_kind"] == "resumed"
    est_row = _estimate(conn, op_ref)
    assert est_row is not None and est_row["estimated_finish_at"] == "2026-09-09T18:00:00"
    assert conn.execute("SELECT pinned FROM Batches WHERE batch_id='B1'").fetchone()[0] == 1

    # 3. 解钉后 void-preview 预览 after.open_pause 恢复 P1 且 after.finish_estimate 为 None
    unpin_ok = _cmd(client, f"{BATCH_BASE}/{b1_ref}/pin", {"pinned": False}, "unpin-reopen-b1")
    assert unpin_ok.status_code == 200
    prev_ok = client.post(f"{EXEC_BASE}/reports/{r2['report_ref']}/void-preview", json={"input": void_payload})
    assert prev_ok.status_code == 200, prev_ok.get_json()
    prev_data = prev_ok.get_json()["data"]
    assert prev_data["can_confirm"] is True
    assert prev_data["before"]["open_pause"] is None
    assert prev_data["before"]["finish_estimate"] == "2026-09-09T18:00:00"
    assert prev_data["after"]["open_pause"] == {
        "pause_ref": p1_ref,
        "paused_at": "2026-09-09T12:00:00",
        "reason": "换急单",
    }
    assert prev_data["after"]["finish_estimate"] is None

    # 4. 预览之后、确认之前有人重新钉死 B1，拿旧写票确认被核票拦截（stale_write），零写入
    _cmd(client, f"{BATCH_BASE}/{b1_ref}/pin", {"pinned": True}, "repin-before-cf")
    assert_error(
        client.post(
            f"{EXEC_BASE}/reports/{r2['report_ref']}/void",
            json={
                "request_key": "void-r2-stale-01",
                "write_token": prev_data["write_context"]["write_token"],
                "input": void_payload,
            },
        ),
        "stale_write",
        409,
    )
    assert _pauses(conn, op_ref)[0]["closed_kind"] == "resumed"
    est_after_stale = _estimate(conn, op_ref)
    assert est_after_stale is not None and est_after_stale["estimated_finish_at"] == "2026-09-09T18:00:00"

    # 5. 再次解钉并重做预览+确认：确认落库结果与预览 after 完全一致（P1 恢复未关闭、ETA 已删除）
    _cmd(client, f"{BATCH_BASE}/{b1_ref}/pin", {"pinned": False}, "unpin-again-001")
    prev2 = client.post(f"{EXEC_BASE}/reports/{r2['report_ref']}/void-preview", json={"input": void_payload}).get_json()["data"]
    confirm_ok = client.post(
        f"{EXEC_BASE}/reports/{r2['report_ref']}/void",
        json={
            "request_key": "void-r2-confirm1",
            "write_token": prev2["write_context"]["write_token"],
            "input": void_payload,
        },
    )
    assert confirm_ok.status_code == 200, confirm_ok.get_json()
    p1_after = _pauses(conn, op_ref)[0]
    assert p1_after["pause_ref"] == p1_ref and p1_after["closed_kind"] is None and p1_after["closed_at"] is None
    assert _estimate(conn, op_ref) is None
    proj_after = case.task_projection(task_ref)
    assert proj_after.open_pause.to_dict() == prev2["after"]["open_pause"]
    assert proj_after.finish_estimate is None

    # 6. 再次复工 R3 关 P1 + 填 ETA + 更正 R3 回到暂停前（未钉死）→ 同事务恢复 P1 并清 ETA
    r3 = case.command(
        "create",
        task_ref,
        case.values(2, actual_start="2026-09-09T13:00:00", actual_end="2026-09-09T14:00:00", effective_processing_hours=1.0),
    )["data"]["rows"][0]
    assert _pauses(conn, op_ref)[0]["closed_kind"] == "resumed"
    _cmd(
        client,
        f"{EXEC_BASE}/operations/{op_ref}/finish-estimate",
        {"estimated_finish_at": "2026-09-09T19:00:00", "declared_operator": "班长"},
        "corr-reopen-eta",
    )
    assert _estimate(conn, op_ref) is not None
    r3_proj = case.report_projection(r3["report_ref"])
    corr_ok = case.command(
        "correct",
        r3["report_ref"],
        {
            "original_revision_ref": r3_proj.revision_ref,
            "actual_start": "2026-09-09T10:00:00",
            "actual_end": "2026-09-09T11:00:00",
            "reason": "改回暂停前",
            "declared_operator": "班长",
        },
    )
    assert corr_ok["result"] == "committed"
    assert _pauses(conn, op_ref)[0]["closed_kind"] is None
    assert _estimate(conn, op_ref) is None


def test_void_non_reopen_ticket_ignores_batch_pin_and_unpin_changes(ledger_case):
    """普通报工撤销（不会恢复暂停）不把 Batches.pinned 绑进写票：预览后钉死或解钉，原票确认均 200 落库。"""
    case = ledger_case
    clock = [datetime(2026, 9, 9, 12, 0, 0)]
    client = _make_client(case, clock)
    task_ref = case.task(1, case.op_id)
    b1_ref = case.ref("batch", "B1")

    r1 = case.command(
        "create",
        task_ref,
        case.values(2, actual_start="2026-09-09T08:00:00", actual_end="2026-09-09T09:00:00", effective_processing_hours=1.0),
    )["data"]["rows"][0]
    r2 = case.command(
        "create",
        task_ref,
        case.values(2, actual_start="2026-09-09T09:00:00", actual_end="2026-09-09T10:00:00", effective_processing_hours=1.0),
    )["data"]["rows"][0]

    # 1. 未钉状态预览撤销 r2 -> 预览后钉死 B1 -> 持原写票确认仍 200 成功
    r2_proj = case.report_projection(r2["report_ref"])
    void_r2_payload = {"original_revision_ref": r2_proj.revision_ref, "reason": "误报撤销", "declared_operator": "班长"}
    prev_r2 = client.post(f"{EXEC_BASE}/reports/{r2['report_ref']}/void-preview", json={"input": void_r2_payload})
    assert prev_r2.status_code == 200, prev_r2.get_json()
    token_r2 = prev_r2.get_json()["data"]["write_context"]["write_token"]

    assert _cmd(client, f"{BATCH_BASE}/{b1_ref}/pin", {"pinned": True}, "void-pin-after-p1").status_code == 200
    conf_r2 = client.post(
        f"{EXEC_BASE}/reports/{r2['report_ref']}/void",
        json={"request_key": "void-r2-after-pin1", "write_token": token_r2, "input": void_r2_payload},
    )
    assert conf_r2.status_code == 200, conf_r2.get_json()
    assert conf_r2.get_json()["result"] == "committed"

    # 2. 已钉状态预览撤销 r1 -> 预览后解钉 B1 -> 持原写票确认仍 200 成功
    r1_proj = case.report_projection(r1["report_ref"])
    void_r1_payload = {"original_revision_ref": r1_proj.revision_ref, "reason": "误报撤销", "declared_operator": "班长"}
    prev_r1 = client.post(f"{EXEC_BASE}/reports/{r1['report_ref']}/void-preview", json={"input": void_r1_payload})
    assert prev_r1.status_code == 200, prev_r1.get_json()
    token_r1 = prev_r1.get_json()["data"]["write_context"]["write_token"]

    assert _cmd(client, f"{BATCH_BASE}/{b1_ref}/pin", {"pinned": False}, "void-unpin-after1").status_code == 200
    conf_r1 = client.post(
        f"{EXEC_BASE}/reports/{r1['report_ref']}/void",
        json={"request_key": "void-r1-after-unp1", "write_token": token_r1, "input": void_r1_payload},
    )
    assert conf_r1.status_code == 200, conf_r1.get_json()
    assert conf_r1.get_json()["result"] == "committed"
    assert case.task_projection(task_ref).execution_state == "unreported"


def test_external_operation_progress_commands_short_circuit_before_loading_ledger_tables(ledger_case):
    """外协工序调用登记暂停/预计完工直接 409，且 SQL trace 断言未查报工表、暂停表与预计完工表。"""
    case, conn = ledger_case, ledger_case.conn
    ext_op = _seed_external_op(case, "B_EXT_SC", "OP_EXT_SC")
    publish_official_plan(
        conn,
        2,
        [
            {"op_id": case.op_id, "machine_id": "M1", "operator_id": "O1", "start_time": START, "end_time": "2026-09-09T10:00:00"},
            {"op_id": ext_op, "machine_id": None, "operator_id": None, "start_time": START, "end_time": "2026-09-09T10:00:00"},
        ],
    )
    conn.commit()
    case.command("create", case.task(2, ext_op), case.external_values(4))
    ext_ref = _op_ref(conn, ext_op)

    clock = [NOW]
    client = _make_client(case, clock)
    forbidden_tables = (
        "WorkbenchProductionReports",
        "WorkbenchProductionReportRevisions",
        "OperationExecutionPauses",
        "OperationFinishEstimates",
    )

    statements = []
    conn.set_trace_callback(statements.append)
    try:
        assert_error(
            _cmd(
                client,
                f"{EXEC_BASE}/operations/{ext_ref}/pause",
                {"reason": "外协让机", "declared_operator": "班长"},
                "ext-sc-pause-01",
            ),
            "constraint_conflict",
            409,
        )
        pause_forbidden = [
            s for s in statements if s.lstrip().upper().startswith("SELECT") and any(t in s for t in forbidden_tables)
        ]
        assert pause_forbidden == [], pause_forbidden

        statements.clear()
        assert_error(
            _cmd(
                client,
                f"{EXEC_BASE}/operations/{ext_ref}/finish-estimate",
                {"estimated_finish_at": "2026-09-10T18:00:00", "declared_operator": "班长"},
                "ext-sc-eta-0001",
            ),
            "constraint_conflict",
            409,
        )
        eta_forbidden = [
            s for s in statements if s.lstrip().upper().startswith("SELECT") and any(t in s for t in forbidden_tables)
        ]
        assert eta_forbidden == [], eta_forbidden
    finally:
        conn.set_trace_callback(None)


def test_execution_report_timeline_open_segment_pause_truncation_and_fact_fields(ledger_case):
    """execution_report_timeline 统一交出合法开放段、暂停截断历史实占段与 first_actual_start，并与 ExecutionFact 对齐。"""
    from core.services.execution.projection import execution_report_timeline
    from core.services.scheduler.execution.execution_ledger_guard import ledger_fact_changes

    case, conn = ledger_case, ledger_case.conn
    op_ref = _op_ref(conn, case.op_id)
    task_ref = case.task(1, case.op_id)
    m1_ref = case.ref("machine", "M1")
    o1_ref = case.ref("operator", "O1")
    resources = {
        m1_ref: {"ref": m1_ref, "kind": "machine", "available": True, "business_code": "M1"},
        o1_ref: {"ref": o1_ref, "kind": "operator", "available": True, "business_code": "O1"},
    }

    # 1. 无已结束段、仅有唯一合法开放段（10:00 开工）-> first_actual_start 取开放段起点，history_segments 为空
    r_open = case.command(
        "create",
        task_ref,
        {
            "actual_start": "2026-09-09T10:00:00",
            "actual_machine_ref": m1_ref,
            "actual_operator_ref": o1_ref,
            "declared_operator": "班长",
        },
    )["data"]["rows"][0]
    proj_open = case.task_projection(task_ref)
    tl_open = execution_report_timeline(proj_open)
    assert tl_open.open_segment is not None
    assert tl_open.open_segment.start == datetime(2026, 9, 9, 10, 0)
    assert tl_open.open_segment.report.report_ref == r_open["report_ref"]
    assert tl_open.history_segments == ()
    assert tl_open.first_actual_start == datetime(2026, 9, 9, 10, 0)
    assert tl_open.open_pause_ref is None

    # 2. 在 12:00 登记暂停 -> 开放段截断成 [10:00, 12:00)，同时核验 ledger_fact_changes 交出 first_actual_start 与 open_pause_ref
    progress = WorkbenchExecutionProgressService(
        conn, clock=lambda: datetime(2026, 9, 9, 12, 0, 0), actor_provider=lambda: "local-os-user"
    )
    pause_ref = progress.register_pause(
        op_ref, {"reason": "让急单", "declared_operator": "调度员"}, request_key="timeline-pause-00001"
    )["data"]["pause_ref"]
    proj_paused = case.task_projection(task_ref)
    tl_paused = execution_report_timeline(proj_paused)
    assert tl_paused.open_pause_ref == pause_ref
    assert tl_paused.paused_at == datetime(2026, 9, 9, 12, 0)
    assert tl_paused.history_segments == (
        (datetime(2026, 9, 9, 10, 0), datetime(2026, 9, 9, 12, 0), m1_ref, o1_ref, r_open["report_ref"]),
    )
    assert tl_paused.first_actual_start == datetime(2026, 9, 9, 10, 0)

    changes = ledger_fact_changes(
        proj_paused,
        resources,
        source="internal",
        setup_us=0,
        unit_us=1_800_000_000,
        planned_end=datetime(2026, 9, 9, 18, 0),
        evaluated_at=datetime(2026, 9, 9, 12, 30),
    )
    assert changes is not None
    assert changes["first_actual_start"] == datetime(2026, 9, 9, 10, 0)
    assert changes["open_pause_ref"] == pause_ref
    assert changes["execution_frozen_segments"] == (
        (datetime(2026, 9, 9, 10, 0), datetime(2026, 9, 9, 12, 0), "M1", "O1", r_open["report_ref"]),
    )

    # 3. 补录已结束早班段（08:00~09:00）-> history_segments 按时序保留两段，first_actual_start 切到 08:00
    r_early = case.command(
        "create",
        task_ref,
        case.values(2, actual_start="2026-09-09T08:00:00", actual_end="2026-09-09T09:00:00", effective_processing_hours=1.0),
    )["data"]["rows"][0]
    tl_both = execution_report_timeline(case.task_projection(task_ref))
    assert tl_both.first_actual_start == datetime(2026, 9, 9, 8, 0)
    assert tl_both.history_segments == (
        (datetime(2026, 9, 9, 8, 0), datetime(2026, 9, 9, 9, 0), m1_ref, o1_ref, r_early["report_ref"]),
        (datetime(2026, 9, 9, 10, 0), datetime(2026, 9, 9, 12, 0), m1_ref, o1_ref, r_open["report_ref"]),
    )

    # 4. 第二条开放段 -> open_segment 不成立，暂停不截断非法开放段且处置阻断
    r_open2 = case.command(
        "create",
        task_ref,
        {
            "actual_start": "2026-09-09T13:00:00",
            "actual_machine_ref": m1_ref,
            "actual_operator_ref": o1_ref,
            "declared_operator": "班长",
        },
    )["data"]["rows"][0]
    proj_multi = case.task_projection(task_ref)
    tl_multi = execution_report_timeline(proj_multi)
    assert tl_multi.open_segment is None
    assert tl_multi.history_segments == (
        (datetime(2026, 9, 9, 8, 0), datetime(2026, 9, 9, 9, 0), m1_ref, o1_ref, r_early["report_ref"]),
    )
    multi_changes = ledger_fact_changes(
        proj_multi, resources, source="internal", setup_us=0, unit_us=1_800_000_000,
        planned_end=datetime(2026, 9, 9, 18, 0), evaluated_at=datetime(2026, 9, 9, 13, 30),
    )
    assert multi_changes is not None and multi_changes["disposition_kind"] is None and multi_changes["execution_protection_reasons"]

    # 5. 撤销第二条开放段并将第一条开放段改到早于已结束段（08:30 < 09:00）-> open_segment 不成立且处置阻断
    r_open2_proj = case.report_projection(r_open2["report_ref"])
    case.command(
        "report_void",
        r_open2["report_ref"],
        {"original_revision_ref": r_open2_proj.revision_ref, "reason": "撤第二开放段", "declared_operator": "班长"},
    )
    r_open_proj = case.report_projection(r_open["report_ref"])
    case.command(
        "correct",
        r_open["report_ref"],
        {
            "original_revision_ref": r_open_proj.revision_ref,
            "actual_start": "2026-09-09T08:30:00",
            "reason": "时间改早",
            "declared_operator": "班长",
        },
    )
    proj_before = case.task_projection(task_ref)
    tl_before = execution_report_timeline(proj_before)
    assert tl_before.open_segment is None
    assert tl_before.history_segments == (
        (datetime(2026, 9, 9, 8, 0), datetime(2026, 9, 9, 9, 0), m1_ref, o1_ref, r_early["report_ref"]),
    )
    before_changes = ledger_fact_changes(
        proj_before, resources, source="internal", setup_us=0, unit_us=1_800_000_000,
        planned_end=datetime(2026, 9, 9, 18, 0), evaluated_at=datetime(2026, 9, 9, 12, 30),
    )
    assert before_changes is not None and before_changes["disposition_kind"] is None and before_changes["execution_protection_reasons"]

    # 6. 开放段缺实际人员 -> open_segment 不成立且处置阻断；当前实际所在照实取这条开放报工 (M1, None)，不回退到已闭合的早班段
    r_open_proj2 = case.report_projection(r_open["report_ref"])
    case.command(
        "correct",
        r_open["report_ref"],
        {
            "original_revision_ref": r_open_proj2.revision_ref,
            "actual_start": "2026-09-09T10:00:00",
            "actual_operator_ref": None,
            "reason": "清除人员",
            "declared_operator": "班长",
        },
    )
    proj_missing = case.task_projection(task_ref)
    tl_missing = execution_report_timeline(proj_missing)
    assert tl_missing.open_segment is None
    assert tl_missing.actual_resources == (m1_ref, None)
    assert tl_missing.history_segments == (
        (datetime(2026, 9, 9, 8, 0), datetime(2026, 9, 9, 9, 0), m1_ref, o1_ref, r_early["report_ref"]),
    )
    missing_changes = ledger_fact_changes(
        proj_missing, resources, source="internal", setup_us=0, unit_us=1_800_000_000,
        planned_end=datetime(2026, 9, 9, 18, 0), evaluated_at=datetime(2026, 9, 9, 12, 30),
    )
    assert missing_changes is not None and missing_changes["disposition_kind"] is None
    assert "execution_ledger_actual_resource_missing_or_multiple" in missing_changes["execution_protection_reasons"]


def _a14_run_and_adopt(case, batches, *, now: datetime, start_date: str, end_date: str, key_prefix: str):
    settings = case.settings(*batches, start_date=start_date, end_date=end_date)
    prepared = PreflightService(case.conn).evaluate_input(settings, material_day=now.date().isoformat(), evaluated_at=now)
    assert not prepared.blockers, prepared.blockers
    input_ref = issue_preflight_input_token(prepared)[0]
    rsvc = run_svc_factory(case.conn, clock=lambda: now)
    prev = rsvc.preview(admit_preflight_input_token(input_ref), now=now)
    accepted = rsvc.accept(input_ref, prev["write_context"]["write_token"], f"b5r5-{key_prefix}-run-0001")
    computed = WorkbenchRunWorker(case.conn, clock=lambda: now, solve_host=SHARED_SOLVE_HOST).execute(accepted["run_ref"], admit_claim=nullcontext(True))
    assert computed is not None and computed["candidates"], computed
    cand_ref = computed["candidates"][0]["candidate_ref"]
    adopter = WorkbenchRunCandidateAdoptionService(
        case.conn, integration_enabled=True, context_factory=issue_write_context,
        context_admitter=admit_write_context, clock=lambda: now,
    )
    aprev = adopter.preview(cand_ref)
    assert aprev["validation"]["can_adopt"] is True, aprev
    res = adopter.adopt(cand_ref, aprev["write_context"]["write_token"], f"b5r5-{key_prefix}-adopt-01", CAND_INTENT)
    assert res["result"] == "committed", res
    return res["data"]["official_plan"]


def _a14_field_task(field_api: FieldAPI, task_ref: str):
    row = next(item for item in field_api.read()["data"]["tasks"] if item["task_ref"] == task_ref)
    return field_api.detail(row)


def _a14_setup_paused_frozen_v2(case, monkeypatch):
    """A14 共享真实准备：08:00 开放单(1件 M2/O2) -> 10:00 暂停 -> V2 冻结 08:00–10:00 -> 复工报完余下 3 件达 4/4 仍 partial。"""
    case.conn.execute(
        "UPDATE WorkbenchCalendarDefaults SET periods_json=? WHERE singleton=1",
        (json.dumps([{"start": "07:00", "end": "18:00", "day_offset": 0}]),),
    )
    case.conn.executescript("""
        INSERT OR IGNORE INTO OperatorMachine(operator_id, machine_id) VALUES ('O2', 'M1'), ('O1', 'M2');
    """)
    batch_command(case, "B1", quantity=4)
    case.batch("B2", quantity=2, due_date="2026-09-12")
    b2_op = case.operation("B2", seq=1, machine_id="M2", operator_id="O2", setup_us=0, unit_us=3_600_000_000)
    case.conn.commit()

    now = [datetime(2026, 9, 10, 7, 0)]
    clock = lambda: now[0]  # noqa: E731
    install_wall_clock(case.app, clock)
    monkeypatch.setattr(public_token_registry.time, "time", lambda: now[0].timestamp())
    field_api = FieldAPI(case)
    install_wall_clock(field_api.app, clock)

    v1 = _a14_run_and_adopt(case, ("B1", "B2"), now=now[0], start_date="2026-09-10", end_date="2026-09-12", key_prefix="a14-v1")
    m1_ref, o1_ref = case.ref("machine", "M1"), case.ref("operator", "O1")
    m2_ref, o2_ref = case.ref("machine", "M2"), case.ref("operator", "O2")
    b1_op_ref = _op_ref(case.conn, case.op_id)
    b1_task_v1 = case.task(v1["version"], case.op_id)

    now[0] = datetime(2026, 9, 10, 8, 5)
    open_res = field_api.create(
        {"actual_start": "2026-09-10T08:00:00", "completed_quantity": 1, "effective_processing_hours": 1.0,
         "actual_machine_ref": m2_ref, "actual_operator_ref": o2_ref, "declared_operator": "班长"},
        _a14_field_task(field_api, b1_task_v1),
    )
    assert open_res["result"] == "committed"
    open_ref = open_res["data"]["rows"][0]["report_ref"]

    now[0] = datetime(2026, 9, 10, 10, 0)
    assert WorkbenchExecutionProgressService(case.conn, clock=clock).register_pause(
        b1_op_ref, {"reason": "暂停让机", "declared_operator": "班长"}, request_key="a14-pause-1000-01"
    )["result"] == "committed"

    now[0] = datetime(2026, 9, 10, 10, 5)
    v2 = _a14_run_and_adopt(case, ("B1", "B2"), now=now[0], start_date="2026-09-10", end_date="2026-09-12", key_prefix="a14-v2")
    b1_task_v2 = case.task(v2["version"], case.op_id)
    b2_task_v2 = case.task(v2["version"], b2_op)

    now[0] = datetime(2026, 9, 10, 13, 5)
    resume_res = field_api.create(
        {"actual_start": "2026-09-10T11:00:00", "actual_end": "2026-09-10T13:00:00",
         "completed_quantity": 3, "effective_processing_hours": 2.0,
         "actual_machine_ref": m2_ref, "actual_operator_ref": o2_ref, "declared_operator": "班长"},
        _a14_field_task(field_api, b1_task_v2),
    )
    assert resume_res["result"] == "committed"
    resume_ref = resume_res["data"]["rows"][0]["report_ref"]

    b1_detail = _a14_field_task(field_api, b1_task_v2)
    assert b1_detail["execution"]["known_completed_quantity"] == 4
    assert b1_detail["execution"]["execution_state"] == "partial"
    r_open = next(r for r in b1_detail["execution"]["reports"] if r["report_ref"] == open_ref)
    r_resume = next(r for r in b1_detail["execution"]["reports"] if r["report_ref"] == resume_ref)
    assert r_open["actual_end"] is None
    return {
        "case": case, "field_api": field_api, "now": now, "clock": clock,
        "b1_op_ref": b1_op_ref, "b1_task_v2": b1_task_v2, "b2_task_v2": b2_task_v2,
        "b2_op": b2_op, "r_open": r_open, "r_resume": r_resume,
        "m1_ref": m1_ref, "o1_ref": o1_ref, "m2_ref": m2_ref, "o2_ref": o2_ref,
    }


def _a14_xlsx_row(ctx, report_no: str, **overrides):
    row = {
        "report_no": report_no, "batch_id": "B1", "operation_label": "1 Turning",
        "completed_quantity": "", "actual_start": "", "actual_end": "",
        "effective_processing_hours": "", "machine_label": "", "operator_label": "", "remark": "",
        **identity_values({"task_ref": ctx["b1_task_v2"], "operation_ref": ctx["b1_op_ref"], "piece_id": None}),
        "planned_machine_label": None, "planned_operator_label": None,
    }
    row.update(overrides)
    return row


@pytest.mark.parametrize("channel", ["single_correct", "multi_xlsx"])
def test_a14_frozen_segment_consistent_completion_allows_closeout_and_v3_keeps_only_b2(trial_case, monkeypatch, channel):
    """A14 正例（单行更正 + 多行 XLSX）：给跨版暂停冻结原单补入同一冻结终点 10:00（人机不变）放行结案 complete，V3 仅剩 B2。"""
    ctx = _a14_setup_paused_frozen_v2(trial_case, monkeypatch)
    case, field_api, now = ctx["case"], ctx["field_api"], ctx["now"]
    r_open, r_resume = ctx["r_open"], ctx["r_resume"]

    if channel == "single_correct":
        resp = field_api.client.post(
            f"{EXEC_BASE}/reports/{r_open['report_ref']}/correct",
            json=field_api.body(
                r_open["write_context"],
                {"original_revision_ref": r_open["revision_ref"], "actual_end": "2026-09-10T10:00:00",
                 "reason": "补齐暂停冻结终点", "declared_operator": "班长"},
            ),
        )
        assert success(resp)["result"] == "committed"
    else:
        xlsx = encode_reports([
            _a14_xlsx_row(ctx, r_resume["report_no"], remark="本版补备注"),
            _a14_xlsx_row(ctx, r_open["report_no"], actual_end="2026-09-10 10:00:00"),
        ], summaries=(), metadata=())
        prev = success(field_api.upload(xlsx))
        assert prev["data"]["can_confirm"] is True, prev
        assert [row["result"] for row in prev["data"]["rows"]] == ["supplement", "supplement"]
        assert success(field_api.client.post(f"{EXEC_BASE}/files/confirm", json=field_api.confirm_body(prev)))["result"] == "committed"

    b1_after = _a14_field_task(field_api, ctx["b1_task_v2"])
    assert b1_after["execution"]["execution_state"] == "complete"
    assert b1_after["execution"]["confirmed_finish"] == "2026-09-10T13:00:00"

    now[0] = datetime(2026, 9, 11, 7, 0)
    v3 = _a14_run_and_adopt(case, ("B1", "B2"), now=now[0], start_date="2026-09-11", end_date="2026-09-13", key_prefix=f"a14-v3-{channel}")
    v3_batches = {
        row[0]
        for row in case.conn.execute(
            "SELECT bo.batch_id FROM Schedule s JOIN BatchOperations bo ON bo.id=s.op_id WHERE s.version=?",
            (v3["version"],),
        )
    }
    assert v3_batches == {"B2"}, v3_batches


@pytest.mark.parametrize("drifts", [1, 2], ids=["drift-once-reruns", "drift-twice-stale"])
@pytest.mark.parametrize("path", ["preview", "confirm"])
def test_a14_frozen_segments_read_after_snapshot_reads_at_stamp_and_reruns_when_database_moved(
        trial_case, monkeypatch, path, drifts):
    """A14 多行 XLSX 给跨版暂停冻结原单补冻结终点：冻结段要等核对算到这一行才知道要读，读快照关闭后在读出事实时的库版本上
    补读，读快照外的核对不发一条自动提交 SQL。核对开始前另一条连接提交了一笔无关写入：补读发现库已变，不读冻结段就抛出，
    预检与确认各整轮重读重核一次后照常放行；连续两轮都变就返回 snapshot_stale，报工一行不写。"""
    import sqlite3
    from contextlib import closing

    from core.infrastructure.transaction import has_active_transaction_on_current_thread
    from core.services.workbench.command_prefetch import FactsChanged
    from core.services.workbench.execution.production_report import WorkbenchProductionReportService

    ctx = _a14_setup_paused_frozen_v2(trial_case, monkeypatch)
    case, field_api = ctx["case"], ctx["field_api"]
    xlsx = encode_reports([
        _a14_xlsx_row(ctx, ctx["r_resume"]["report_no"], remark="本版补备注"),
        _a14_xlsx_row(ctx, ctx["r_open"]["report_no"], actual_end="2026-09-10 10:00:00"),
    ], summaries=(), metadata=())
    preview = success(field_api.upload(xlsx)) if path == "confirm" else None
    revisions = case.conn.execute("SELECT COUNT(*) FROM WorkbenchProductionReportRevisions").fetchone()[0]
    windows, prepare = [], WorkbenchProductionReportService.prepare_file_batch

    def prepare_after_snapshot(service, *args, **kwargs):
        window = {"active": has_active_transaction_on_current_thread() or service.conn.in_transaction, "sql": [],
                  "stale": False}
        service.conn.set_trace_callback(lambda sql: window["sql"].append((sql, service.conn.in_transaction)))
        try:
            if len(windows) < drifts:
                with closing(sqlite3.connect(field_api.path, timeout=0.2, isolation_level=None)) as other:
                    other.execute("PRAGMA busy_timeout = 200")
                    other.execute("BEGIN IMMEDIATE")
                    other.execute("INSERT INTO Suppliers(supplier_id,name) VALUES (?,?)",
                                  ("LOCK-FREE-" + str(len(windows)), "并发写者"))
                    other.execute("COMMIT")
            return prepare(service, *args, **kwargs)
        except FactsChanged:
            window["stale"] = True
            raise
        finally:
            service.conn.set_trace_callback(None)
            windows.append(window)

    monkeypatch.setattr(WorkbenchProductionReportService, "prepare_file_batch", prepare_after_snapshot)
    if path == "preview":
        response = field_api.upload(xlsx)
    else:
        assert preview is not None
        response = field_api.client.post(f"{EXEC_BASE}/files/confirm", json=field_api.confirm_body(preview))

    frozen_reads = [[sql for sql, _ in window["sql"] if "FROM ScheduleFrozenSegments" in sql] for window in windows]
    assert [window["active"] for window in windows] == [False, False]
    assert [[sql for sql, open_tx in window["sql"] if not open_tx and not sql.startswith("BEGIN")]
            for window in windows] == [[], []]
    assert [window["stale"] for window in windows] == [True, drifts == 2]
    assert [bool(sqls) for sqls in frozen_reads] == [False, drifts == 1]
    stored = case.conn.execute("SELECT COUNT(*) FROM WorkbenchProductionReportRevisions").fetchone()[0]
    if drifts == 1:
        body = success(response)
        if path == "preview":
            assert body["data"]["can_confirm"] is True
            assert [row["result"] for row in body["data"]["rows"]] == ["supplement", "supplement"]
        else:
            assert body["result"] == "committed" and stored > revisions
            assert _a14_field_task(field_api, ctx["b1_task_v2"])["execution"]["execution_state"] == "complete"
    else:
        assert response.status_code == 409, response.get_data(as_text=True)
        assert response.get_json()["error"]["code"] == "snapshot_stale"
        assert stored == revisions


@pytest.mark.parametrize(
    ("case_kind", "expected_codes"),
    [
        ("single_offset_0959", {"adopted_actual_period_changed"}),
        ("single_change_machine", {"adopted_actual_resource_changed"}),
        ("single_change_operator", {"adopted_actual_resource_changed"}),
        ("single_change_qty", {"adopted_execution_basis_changed"}),
        ("single_reverse_clear", {"adopted_actual_period_changed"}),
        ("multi_xlsx_offset_0959", {"adopted_actual_period_changed"}),
    ],
)
def test_a14_frozen_segment_deviations_and_reverse_clear_reject_409_zero_write(trial_case, monkeypatch, case_kind, expected_codes):
    """A14 采用保护反例（单行表单更正 + 多行 XLSX 09:59 偏移）：偏移 09:59、表单换设备/人员/改数量、已补 10:00 反向清空均 409 拒绝且零写入。"""
    ctx = _a14_setup_paused_frozen_v2(trial_case, monkeypatch)
    case, field_api = ctx["case"], ctx["field_api"]
    r_open, r_resume = ctx["r_open"], ctx["r_resume"]

    if case_kind == "single_reverse_clear":
        assert success(field_api.client.post(
            f"{EXEC_BASE}/reports/{r_open['report_ref']}/correct",
            json=field_api.body(
                r_open["write_context"],
                {"original_revision_ref": r_open["revision_ref"], "actual_end": "2026-09-10T10:00:00",
                 "reason": "先合法补齐", "declared_operator": "班长"},
            ),
        ))["result"] == "committed"
        b1_done = _a14_field_task(field_api, ctx["b1_task_v2"])
        r_open = next(r for r in b1_done["execution"]["reports"] if r["report_ref"] == r_open["report_ref"])

    before = all_rows(case.conn)
    if case_kind.startswith("single_"):
        patches = {
            "single_offset_0959": {"actual_end": "2026-09-10T09:59:00"},
            "single_change_machine": {"actual_end": "2026-09-10T10:00:00", "actual_machine_ref": ctx["m1_ref"]},
            "single_change_operator": {"actual_end": "2026-09-10T10:00:00", "actual_operator_ref": ctx["o1_ref"]},
            "single_change_qty": {"actual_end": "2026-09-10T10:00:00", "completed_quantity": 0},
            "single_reverse_clear": {"actual_end": None},
        }[case_kind]
        resp = field_api.client.post(
            f"{EXEC_BASE}/reports/{r_open['report_ref']}/correct",
            json=field_api.body(
                r_open["write_context"],
                {"original_revision_ref": r_open["revision_ref"], "reason": "反例校验", "declared_operator": "班长", **patches},
            ),
        )
        assert resp.status_code == 409, resp.get_data(as_text=True)
        err = resp.get_json()["error"]
        assert err["code"] == "constraint_conflict"
        assert expected_codes.issubset({c["code"] for c in err["conflicts"]}), err
        if case_kind == "single_reverse_clear":
            assert {c["code"] for c in err["conflicts"]} == {"adopted_actual_period_changed"}, err
        assert all_rows(case.conn) == before
    else:
        xlsx = encode_reports([
            _a14_xlsx_row(ctx, r_resume["report_no"], remark="本版补备注"),
            _a14_xlsx_row(ctx, r_open["report_no"], actual_end="2026-09-10 09:59:00"),
        ], summaries=(), metadata=())
        prev = success(field_api.upload(xlsx))["data"]
        assert prev["can_confirm"] is False and prev["summary"]["rejected"] == 1, prev
        row2 = prev["rows"][1]
        assert row2["row"] == 3 and row2["result"] == "rejected"
        assert row2["errors"][0]["code"] == "constraint_conflict"
        assert expected_codes.issubset({c["code"] for c in row2["errors"][0]["conflicts"]}), row2
        assert all_rows(case.conn) == before


@pytest.mark.parametrize(
    ("field_name", "overrides"),
    [
        ("machine", {"actual_end": "2026-09-10 10:00:00", "machine_label": "M1"}),
        ("operator", {"actual_end": "2026-09-10 10:00:00", "operator_label": "O1"}),
        ("quantity", {"actual_end": "2026-09-10 10:00:00", "completed_quantity": 0}),
    ],
)
def test_a14_multi_xlsx_supplement_forbids_overwriting_filled_fields_zero_write(trial_case, monkeypatch, field_name, overrides):
    """A14 文件准入规则：暂停旧单已填数量 1 及 M2/O2，XLSX 改设备/人员/数量先被“补齐禁覆写”拒绝（第 3 行、conflicts=[]、零写入）。"""
    ctx = _a14_setup_paused_frozen_v2(trial_case, monkeypatch)
    case, field_api = ctx["case"], ctx["field_api"]
    r_open, r_resume = ctx["r_open"], ctx["r_resume"]
    before = all_rows(case.conn)

    xlsx = encode_reports([
        _a14_xlsx_row(ctx, r_resume["report_no"], remark=f"本版补备注-{field_name}"),
        _a14_xlsx_row(ctx, r_open["report_no"], **overrides),
    ], summaries=(), metadata=())
    prev = success(field_api.upload(xlsx))["data"]
    assert prev["can_confirm"] is False and prev["summary"]["rejected"] == 1, prev
    row2 = prev["rows"][1]
    assert row2["row"] == 3 and row2["result"] == "rejected"
    err = row2["errors"][0]
    assert err["code"] == "constraint_conflict"
    assert "文件导入只能补齐原报工的空项，不能改动已经填过的内容" in err["message"]
    assert err["conflicts"] == [], row2
    assert all_rows(case.conn) == before


def _track_frozen_segment_reads(field_api: FieldAPI):
    """在 field_api 每次请求的 SQLite 连接上挂载 set_authorizer，仅在显式开启记录期间追踪 ScheduleFrozenSegments 读访问。"""
    reads: list = []
    recording = [False]

    def _authorize(action, arg1, arg2, _db_name, _trigger_name):
        if recording[0] and action == sqlite3.SQLITE_READ and arg1 == "ScheduleFrozenSegments":
            reads.append(arg2)
        return sqlite3.SQLITE_OK

    @field_api.app.before_request
    def _attach_authorizer():
        g.db.set_authorizer(_authorize)

    @contextmanager
    def _record():
        recording[0] = True
        try:
            yield reads
        finally:
            recording[0] = False

    return reads, _record


def test_a14_frozen_zero_qty_void_still_rejected_and_current_version_writes_zero_graph_reads(trial_case, monkeypatch):
    """A14 边界：撤销被冻结零数量中段继续 409 拒绝且零读图；本版普通新增/修订（单行与 XLSX）零次读取冻结图。"""
    case = trial_case
    case.conn.execute(
        "UPDATE WorkbenchCalendarDefaults SET periods_json=? WHERE singleton=1",
        (json.dumps([{"start": "07:00", "end": "18:00", "day_offset": 0}]),),
    )
    case.conn.executescript("""
        INSERT OR IGNORE INTO OperatorMachine(operator_id, machine_id) VALUES ('O2', 'M1'), ('O1', 'M2');
    """)
    batch_command(case, "B1", quantity=4)
    case.batch("B2", quantity=2, due_date="2026-09-12")
    b2_op = case.operation("B2", seq=1, machine_id="M2", operator_id="O2", setup_us=0, unit_us=3_600_000_000)
    case.batch("B3", quantity=2, due_date="2026-09-12")
    b3_op = case.operation("B3", seq=1, machine_id="M2", operator_id="O2", setup_us=0, unit_us=3_600_000_000)
    case.conn.commit()

    now = [datetime(2026, 9, 10, 7, 0)]
    clock = lambda: now[0]  # noqa: E731
    install_wall_clock(case.app, clock)
    monkeypatch.setattr(public_token_registry.time, "time", lambda: now[0].timestamp())
    field_api = FieldAPI(case)
    install_wall_clock(field_api.app, clock)
    frozen_reads, record_frozen_reads = _track_frozen_segment_reads(field_api)

    v1 = _a14_run_and_adopt(case, ("B1", "B2", "B3"), now=now[0], start_date="2026-09-10", end_date="2026-09-12", key_prefix="a14-z-v1")
    m1_ref, o1_ref = case.ref("machine", "M1"), case.ref("operator", "O1")
    m2_ref, o2_ref = case.ref("machine", "M2"), case.ref("operator", "O2")
    b1_task_v1 = case.task(v1["version"], case.op_id)
    b3_task_v1 = case.task(v1["version"], b3_op)
    b3_op_ref = _op_ref(case.conn, b3_op)

    now[0] = datetime(2026, 9, 10, 11, 5)
    refs = []
    for qty, start, end in ((2, "08:00:00", "09:00:00"), (0, "09:00:00", "10:00:00"), (2, "10:00:00", "11:00:00")):
        res = field_api.create(
            {"actual_start": f"2026-09-10T{start}", "actual_end": f"2026-09-10T{end}",
             "completed_quantity": qty, "effective_processing_hours": 1.0,
             "actual_machine_ref": m1_ref, "actual_operator_ref": o1_ref, "declared_operator": "班长"},
            _a14_field_task(field_api, b1_task_v1),
        )
        refs.append(res["data"]["rows"][0]["report_ref"])
    b3_open_res = field_api.create(
        {"actual_start": "2026-09-10T08:00:00", "completed_quantity": 1,
         "actual_machine_ref": m2_ref, "actual_operator_ref": o2_ref, "declared_operator": "班长"},
        _a14_field_task(field_api, b3_task_v1),
    )
    b3_open_ref = b3_open_res["data"]["rows"][0]["report_ref"]
    assert WorkbenchExecutionProgressService(case.conn, clock=clock).register_pause(
        b3_op_ref, {"reason": "跨版正对照暂停", "declared_operator": "班长"}, request_key="a14-z-b3-pause-01",
    )["result"] == "committed"

    now[0] = datetime(2026, 9, 10, 11, 10)
    v2 = _a14_run_and_adopt(case, ("B1", "B2", "B3"), now=now[0], start_date="2026-09-10", end_date="2026-09-12", key_prefix="a14-z-v2")
    b1_task_v2 = case.task(v2["version"], case.op_id)
    b2_task_v2 = case.task(v2["version"], b2_op)
    b3_task_v2 = case.task(v2["version"], b3_op)
    b2_op_ref = _op_ref(case.conn, b2_op)

    # 1. 撤销被 V2 冻结的零数量中段 -> 继续 409 拒绝且 SQLite 连接 0 次读 ScheduleFrozenSegments。
    mid_rec = next(r for r in _a14_field_task(field_api, b1_task_v2)["execution"]["reports"] if r["report_ref"] == refs[1])
    void_payload = {"original_revision_ref": mid_rec["revision_ref"], "reason": "尝试撤零量中段", "declared_operator": "班长"}
    with record_frozen_reads():
        vprev = success(field_api.client.post(f"{EXEC_BASE}/reports/{mid_rec['report_ref']}/void-preview", json={"input": void_payload}))["data"]
    assert vprev["can_confirm"] is False
    assert {c["code"] for c in vprev["downstream_impacts"]} == {"adopted_actual_period_changed", "adopted_actual_resource_changed"}
    assert frozen_reads == []

    # 2. 本版 V2 普通单行新增 + 单行更正 + XLSX 新增 -> 隔离准备阶段读取后，写操作全程 0 次读 ScheduleFrozenSegments。
    b2_detail = field_api.detail(_a14_field_task(field_api, b2_task_v2))
    with record_frozen_reads():
        b2_create = success(field_api.client.post(
            f"{EXEC_BASE}/tasks/{b2_detail['task_ref']}/reports",
            json=field_api.body(
                b2_detail["execution"]["write_context"],
                {"actual_start": "2026-09-10T08:00:00", "actual_end": "2026-09-10T09:00:00",
                 "completed_quantity": 1, "effective_processing_hours": 1.0,
                 "actual_machine_ref": m2_ref, "actual_operator_ref": o2_ref, "declared_operator": "班长"},
            ),
        ))
    assert b2_create["result"] == "committed"
    b2_rep = _a14_field_task(field_api, b2_task_v2)["execution"]["reports"][0]
    xlsx_new = encode_reports([{
        "report_no": "", "batch_id": "B2", "operation_label": "1 Turning",
        "completed_quantity": 1, "actual_start": "2026-09-10 09:00:00", "actual_end": "2026-09-10 10:00:00",
        "effective_processing_hours": 1.0, "machine_label": "M2", "operator_label": "O2", "remark": "本版XLSX新增",
        **identity_values({"task_ref": b2_task_v2, "operation_ref": b2_op_ref, "piece_id": None}),
        "planned_machine_label": "M2", "planned_operator_label": "O2",
    }], summaries=(), metadata=())
    with record_frozen_reads():
        assert success(field_api.client.post(
            f"{EXEC_BASE}/reports/{b2_rep['report_ref']}/correct",
            json=field_api.body(
                b2_rep["write_context"],
                {"original_revision_ref": b2_rep["revision_ref"], "remark": "本版更正备注",
                 "reason": "补充说明", "declared_operator": "班长"},
            ),
        ))["result"] == "committed"
        xprev = success(field_api.upload(xlsx_new))
        assert xprev["data"]["can_confirm"] is True
        assert success(field_api.client.post(f"{EXEC_BASE}/files/confirm", json=field_api.confirm_body(xprev)))["result"] == "committed"
    assert frozen_reads == []

    # 正对照：同探针下跨版开放原单补齐终点会真实读取 ScheduleFrozenSegments，证伪探针空跑。
    b3_open_rec = next(
        r for r in _a14_field_task(field_api, b3_task_v2)["execution"]["reports"] if r["report_ref"] == b3_open_ref
    )
    with record_frozen_reads():
        sup_resp = field_api.client.post(
            f"{EXEC_BASE}/reports/{b3_open_rec['report_ref']}/correct",
            json=field_api.body(
                b3_open_rec["write_context"],
                {"original_revision_ref": b3_open_rec["revision_ref"], "actual_end": "2026-09-10T11:05:00",
                 "reason": "跨版补齐终点正对照", "declared_operator": "班长"},
            ),
        )
    assert sup_resp.status_code == 200 and sup_resp.get_json()["result"] == "committed", sup_resp.get_json()
    assert len(frozen_reads) > 0


def test_a14_prefix_cross_version_qty_then_end_matches_single_and_zero_graph_reads(trial_case, monkeypatch):
    """A14 前缀取证 ①：原数量为空、ETA 有效并采用到 V2 的跨版开放单，Excel 第 2 行补数量、第 3 行补结束时间；
    单传第 2 行 vs 合传第 2+3 行的第 2 行主错/文案/conflicts 完全一致（仅 adopted_execution_basis_changed），且单传第 2 行零读冻结图。"""
    case = trial_case
    case.conn.execute(
        "UPDATE WorkbenchCalendarDefaults SET periods_json=? WHERE singleton=1",
        (json.dumps([{"start": "07:00", "end": "18:00", "day_offset": 0}]),),
    )
    batch_command(case, "B1", quantity=4)
    case.conn.commit()

    now = [datetime(2026, 9, 10, 7, 0)]
    clock, field_api = sync_clocks(case, monkeypatch, now)
    frozen_reads, record_frozen_reads = _track_frozen_segment_reads(field_api)

    v1 = _a14_run_and_adopt(case, ("B1",), now=now[0], start_date="2026-09-10", end_date="2026-09-12", key_prefix="a14-p1-v1")
    b1_op_ref = _op_ref(case.conn, case.op_id)
    b1_task_v1 = case.task(v1["version"], case.op_id)
    m1_ref, o1_ref = case.ref("machine", "M1"), case.ref("operator", "O1")

    now[0] = datetime(2026, 9, 10, 8, 5)
    open_res = field_api.create(
        {"actual_start": "2026-09-10T08:00:00", "actual_machine_ref": m1_ref,
         "actual_operator_ref": o1_ref, "declared_operator": "班长"},
        _a14_field_task(field_api, b1_task_v1),
    )
    assert open_res["result"] == "committed"
    open_ref = open_res["data"]["rows"][0]["report_ref"]

    now[0] = datetime(2026, 9, 10, 8, 10)
    assert WorkbenchExecutionProgressService(case.conn, clock=clock).set_finish_estimate(
        b1_op_ref, {"estimated_finish_at": "2026-09-10T12:00:00", "declared_operator": "班长"},
        request_key="a14-p1-eta-1200-01",
    )["result"] == "committed"

    now[0] = datetime(2026, 9, 10, 9, 0)
    v2 = _a14_run_and_adopt(case, ("B1",), now=now[0], start_date="2026-09-10", end_date="2026-09-12", key_prefix="a14-p1-v2")
    b1_task_v2 = case.task(v2["version"], case.op_id)
    r_open = next(r for r in _a14_field_task(field_api, b1_task_v2)["execution"]["reports"] if r["report_ref"] == open_ref)
    assert r_open["completed_quantity"] is None and r_open["actual_end"] is None

    base_ctx = {"b1_task_v2": b1_task_v2, "b1_op_ref": b1_op_ref}
    row_qty = _a14_xlsx_row(base_ctx, r_open["report_no"], completed_quantity=1)
    row_end = _a14_xlsx_row(base_ctx, r_open["report_no"], actual_end="2026-09-10 08:50:00")
    before = all_rows(case.conn)

    with record_frozen_reads():
        single_prev = success(field_api.upload(encode_reports([row_qty], summaries=(), metadata=())))["data"]
    assert frozen_reads == []
    assert single_prev["can_confirm"] is False and single_prev["summary"]["rejected"] == 1, single_prev
    assert single_prev["rows"][0]["row"] == 2 and single_prev["rows"][0]["result"] == "rejected"
    err_single = single_prev["rows"][0]["errors"][0]
    assert err_single["code"] == "constraint_conflict"
    assert {c["code"] for c in err_single["conflicts"]} == {"adopted_execution_basis_changed"}, err_single

    # 正对照：同文件补数量及结束时间（跨版补齐终点）真实读取 ScheduleFrozenSegments，证明同探针能捕获冻结段查询。
    with record_frozen_reads():
        multi_prev = success(field_api.upload(encode_reports([row_qty, row_end], summaries=(), metadata=())))["data"]
    assert len(frozen_reads) > 0
    assert multi_prev["can_confirm"] is False and multi_prev["summary"]["rejected"] == 1, multi_prev
    assert multi_prev["rows"][0]["row"] == 2 and multi_prev["rows"][0]["result"] == "rejected"
    assert multi_prev["rows"][0]["errors"][0] == err_single
    assert all_rows(case.conn) == before


def test_a14_prefix_0959_followed_by_same_batch_successor_excludes_downstream_conflict(trial_case, monkeypatch):
    """A14 前缀取证 ②：第 2 行把冻结终点 10:00 错填 09:59、第 3 行追加同批 B1 真实第 2 道后道报工；
    第 2 行与单传截短文件错误完全一致，绝不混入 downstream_time_conflict，且整批零写入。"""
    case = trial_case
    case.conn.execute(
        "UPDATE WorkbenchCalendarDefaults SET periods_json=? WHERE singleton=1",
        (json.dumps([{"start": "07:00", "end": "18:00", "day_offset": 0}]),),
    )
    case.conn.execute("UPDATE BatchOperations SET unit_us=1800000000 WHERE id=?", (case.op_id,))
    batch_command(case, "B1", quantity=4)
    b1_op2 = case.operation("B1", seq=2, machine_id="M2", operator_id="O2", setup_us=0, unit_us=1_800_000_000)
    case.conn.commit()

    now = [datetime(2026, 9, 10, 7, 0)]
    clock, field_api = sync_clocks(case, monkeypatch, now)

    v1 = _a14_run_and_adopt(case, ("B1",), now=now[0], start_date="2026-09-10", end_date="2026-09-12", key_prefix="a14-p2-v1")
    b1_op1_ref, b1_op2_ref = _op_ref(case.conn, case.op_id), _op_ref(case.conn, b1_op2)
    b1_task1_v1 = case.task(v1["version"], case.op_id)
    m1_ref, o1_ref = case.ref("machine", "M1"), case.ref("operator", "O1")

    now[0] = datetime(2026, 9, 10, 8, 5)
    open_res = field_api.create(
        {"actual_start": "2026-09-10T08:00:00", "completed_quantity": 1, "effective_processing_hours": 1.0,
         "actual_machine_ref": m1_ref, "actual_operator_ref": o1_ref, "declared_operator": "班长"},
        _a14_field_task(field_api, b1_task1_v1),
    )
    assert open_res["result"] == "committed"
    open_ref = open_res["data"]["rows"][0]["report_ref"]

    now[0] = datetime(2026, 9, 10, 10, 0)
    assert WorkbenchExecutionProgressService(case.conn, clock=clock).register_pause(
        b1_op1_ref, {"reason": "暂停让机", "declared_operator": "班长"}, request_key="a14-p2-pause-1000-01",
    )["result"] == "committed"

    now[0] = datetime(2026, 9, 10, 10, 5)
    v2 = _a14_run_and_adopt(case, ("B1",), now=now[0], start_date="2026-09-10", end_date="2026-09-12", key_prefix="a14-p2-v2")
    b1_task1_v2 = case.task(v2["version"], case.op_id)
    b1_task2_v2 = case.task(v2["version"], b1_op2)

    now[0] = datetime(2026, 9, 10, 11, 20)
    assert field_api.create(
        {"actual_start": "2026-09-10T10:15:00", "actual_end": "2026-09-10T11:15:00",
         "completed_quantity": 3, "effective_processing_hours": 1.0,
         "actual_machine_ref": m1_ref, "actual_operator_ref": o1_ref, "declared_operator": "班长"},
        _a14_field_task(field_api, b1_task1_v2),
    )["result"] == "committed"
    r_open = next(r for r in _a14_field_task(field_api, b1_task1_v2)["execution"]["reports"] if r["report_ref"] == open_ref)

    op1_ctx = {"b1_task_v2": b1_task1_v2, "b1_op_ref": b1_op1_ref}
    row_0959 = _a14_xlsx_row(op1_ctx, r_open["report_no"], actual_end="2026-09-10 09:59:00")
    row_1000 = _a14_xlsx_row(op1_ctx, r_open["report_no"], actual_end="2026-09-10 10:00:00")
    row_successor = {
        "report_no": "", "batch_id": "B1", "operation_label": "2 Turning",
        "completed_quantity": 1, "actual_start": "2026-09-10 10:30:00", "actual_end": "2026-09-10 11:10:00",
        "effective_processing_hours": 0.5, "machine_label": "M2", "operator_label": "O2", "remark": "",
        **identity_values({"task_ref": b1_task2_v2, "operation_ref": b1_op2_ref, "piece_id": None}),
        "planned_machine_label": "M2", "planned_operator_label": "O2",
    }
    before = all_rows(case.conn)

    # 证伪前置：第 2 行合法补 10:00 时通过，第 3 行同批后道 10:30 早于前道完工 11:15 真实触发 upstream_time_conflict。
    valid_then_succ = success(field_api.upload(encode_reports([row_1000, row_successor], summaries=(), metadata=())))["data"]
    assert valid_then_succ["can_confirm"] is False
    assert valid_then_succ["rows"][0]["result"] == "pending"
    assert valid_then_succ["rows"][1]["row"] == 3 and valid_then_succ["rows"][1]["result"] == "rejected"
    assert "upstream_time_conflict" in {c["code"] for c in valid_then_succ["rows"][1]["errors"][0]["conflicts"]}

    # 前缀取证：第 2 行 09:59 单传 vs 后接同批后道，第 2 行错误完全一致（只含采用时段冲突，绝不含 downstream_time_conflict）。
    single_prev = success(field_api.upload(encode_reports([row_0959], summaries=(), metadata=())))["data"]
    assert single_prev["can_confirm"] is False and single_prev["rows"][0]["row"] == 2
    err_single = single_prev["rows"][0]["errors"][0]
    assert err_single["code"] == "constraint_conflict"
    assert {c["code"] for c in err_single["conflicts"]} == {"adopted_actual_period_changed"}, err_single

    multi_prev = success(field_api.upload(encode_reports([row_0959, row_successor], summaries=(), metadata=())))["data"]
    assert multi_prev["can_confirm"] is False and multi_prev["rows"][0]["row"] == 2
    assert multi_prev["rows"][0]["errors"][0] == err_single
    assert all_rows(case.conn) == before


def test_a14_prefix_over_quantity_and_overlap_reports_over_quantity_first_consistently(trial_case, monkeypatch):
    """A14 前缀取证 ③：同一笔新报工同时超量且与旧单闭合时段重叠，单传 vs 末尾追加备注行均统一先报超量且错误完全一致。"""
    case = trial_case
    case.conn.execute(
        "UPDATE WorkbenchCalendarDefaults SET periods_json=? WHERE singleton=1",
        (json.dumps([{"start": "07:00", "end": "18:00", "day_offset": 0}]),),
    )
    batch_command(case, "B1", quantity=4)
    case.conn.commit()

    now = [datetime(2026, 9, 10, 7, 0)]
    _, field_api = sync_clocks(case, monkeypatch, now)

    v1 = _a14_run_and_adopt(case, ("B1",), now=now[0], start_date="2026-09-10", end_date="2026-09-12", key_prefix="a14-p3-v1")
    b1_op_ref = _op_ref(case.conn, case.op_id)
    b1_task_v1 = case.task(v1["version"], case.op_id)
    m1_ref, o1_ref = case.ref("machine", "M1"), case.ref("operator", "O1")

    now[0] = datetime(2026, 9, 10, 12, 0)
    old_res = field_api.create(
        {"actual_start": "2026-09-10T08:00:00", "actual_end": "2026-09-10T10:00:00",
         "completed_quantity": 3, "effective_processing_hours": 2.0,
         "actual_machine_ref": m1_ref, "actual_operator_ref": o1_ref, "declared_operator": "班长"},
        _a14_field_task(field_api, b1_task_v1),
    )
    assert old_res["result"] == "committed"
    r_old = _a14_field_task(field_api, b1_task_v1)["execution"]["reports"][0]

    op_ctx = {"b1_task_v2": b1_task_v1, "b1_op_ref": b1_op_ref}
    row_over_and_overlap = _a14_xlsx_row(
        op_ctx, "",
        completed_quantity=2, actual_start="2026-09-10 09:00:00", actual_end="2026-09-10 11:00:00",
        effective_processing_hours=2.0, machine_label="M1", operator_label="O1",
    )
    row_remark = _a14_xlsx_row(op_ctx, r_old["report_no"], remark="末尾补备注")
    before = all_rows(case.conn)

    single_prev = success(field_api.upload(encode_reports([row_over_and_overlap], summaries=(), metadata=())))["data"]
    assert single_prev["can_confirm"] is False and single_prev["rows"][0]["row"] == 2
    err_single = single_prev["rows"][0]["errors"][0]
    assert err_single["code"] == "constraint_conflict"
    assert "累计完工数量超过了这道工序的目标数量" in err_single["message"]

    multi_prev = success(field_api.upload(encode_reports([row_over_and_overlap, row_remark], summaries=(), metadata=())))["data"]
    assert multi_prev["can_confirm"] is False and multi_prev["rows"][0]["row"] == 2
    assert multi_prev["rows"][0]["errors"][0] == err_single
    assert all_rows(case.conn) == before


def test_a14_same_cross_version_open_report_remark_then_frozen_end_passes_and_closes(trial_case, monkeypatch):
    """A14 前缀取证 ④：同一张跨版开放单先补空备注、再补冻结终点 10:00，修订链连续不断，预览与确认均 200 放行结案。"""
    ctx = _a14_setup_paused_frozen_v2(trial_case, monkeypatch)
    field_api, r_open = ctx["field_api"], ctx["r_open"]

    xlsx = encode_reports([
        _a14_xlsx_row(ctx, r_open["report_no"], remark="先补备注"),
        _a14_xlsx_row(ctx, r_open["report_no"], actual_end="2026-09-10 10:00:00"),
    ], summaries=(), metadata=())
    prev = success(field_api.upload(xlsx))
    assert prev["data"]["can_confirm"] is True, prev
    assert [row["result"] for row in prev["data"]["rows"]] == ["supplement", "supplement"]
    assert success(field_api.client.post(f"{EXEC_BASE}/files/confirm", json=field_api.confirm_body(prev)))["result"] == "committed"

    b1_after = _a14_field_task(field_api, ctx["b1_task_v2"])
    assert b1_after["execution"]["execution_state"] == "complete"
    assert b1_after["execution"]["confirmed_finish"] == "2026-09-10T13:00:00"
    r_after = next(r for r in b1_after["execution"]["reports"] if r["report_ref"] == r_open["report_ref"])
    assert r_after["remark"] == "先补备注"
    assert r_after["actual_end"] == "2026-09-10T10:00:00"


def test_adopted_external_split_arrival_inner_leg_correction_allowed_and_outer_period_protected(trial_case, monkeypatch):
    """外协跨版已采用完工后，允许不改变总体首开/完工、数量与完工状态的分批内段纠错，仍拦截改变首开或终完的更正。"""
    from tests.workbench.trial_support import record_template_births, settle_part_template, sync_operations

    case = trial_case
    case.conn.execute("UPDATE OpTypes SET category='both' WHERE op_type_id='T1'")
    case.conn.execute("INSERT INTO Suppliers(supplier_id,name) VALUES ('S1','外协厂')")
    case.conn.execute("INSERT INTO WorkbenchSupplierOpTypes(supplier_id,op_type_id) VALUES ('S1','T1')")
    case.conn.execute(
        "INSERT INTO ExternalGroups(group_id,part_no,start_seq,end_seq,merge_mode,total_us,supplier_id) "
        "VALUES ('G_SINGLE','P1',1,1,'merged',172800000000,'S1')"
    )
    case.conn.execute(
        "INSERT INTO PartOperations(part_no,seq,op_type_id,op_type_name,source,supplier_id,ext_group_id,"
        "setup_us,unit_us) VALUES ('P1',1,'T1','Turning','external','S1','G_SINGLE',0,0)"
    )
    settle_part_template(case.conn)
    record_template_births(case.conn, "B1")
    (ext_op_id,) = sync_operations(case, "B1", "ext-leg-sync-0001")
    batch_command(case, "B1", quantity=10)
    case.conn.commit()

    now = [datetime(2026, 9, 10, 18, 0)]
    _, field_api = sync_clocks(case, monkeypatch, now)

    v1 = _a14_run_and_adopt(case, ("B1",), now=now[0], start_date="2026-09-07", end_date="2026-09-12", key_prefix="ext-leg-v1")
    t1_v1 = case.task(v1["version"], ext_op_id)
    assert field_api.create(
        {"actual_start": "2026-09-07T08:00:00", "actual_end": "2026-09-08T10:00:00",
         "completed_quantity": 4, "declared_operator": "物流员"},
        _a14_field_task(field_api, t1_v1),
    )["result"] == "committed"
    assert field_api.create(
        {"actual_start": "2026-09-08T10:00:00", "actual_end": "2026-09-09T16:00:00",
         "completed_quantity": 6, "declared_operator": "物流员"},
        _a14_field_task(field_api, t1_v1),
    )["result"] == "committed"

    v2 = _a14_run_and_adopt(case, ("B1",), now=now[0], start_date="2026-09-07", end_date="2026-09-12", key_prefix="ext-leg-v2")
    t1_v2 = case.task(v2["version"], ext_op_id)
    leg1 = _a14_field_task(field_api, t1_v2)["execution"]["reports"][0]

    # 内段分界 10:00 -> 09:00：总体周期仍为 09-07 08:00 至 09-09 16:00、数量 10、状态 complete，放行。
    inner = field_api.client.post(
        f"{EXEC_BASE}/reports/{leg1['report_ref']}/correct",
        json=field_api.body(
            leg1["write_context"],
            {"original_revision_ref": leg1["revision_ref"], "actual_end": "2026-09-08T09:00:00",
             "reason": "核对首批实际到货时刻", "declared_operator": "物流员"},
        ),
    )
    assert success(inner)["result"] == "committed"

    # 改总体首开或总体终完仍 409 拒绝且零写入。
    fresh = _a14_field_task(field_api, t1_v2)["execution"]["reports"]
    leg1_fresh, leg2_fresh = fresh[0], fresh[1]
    before = all_rows(case.conn)
    bad_start = field_api.client.post(
        f"{EXEC_BASE}/reports/{leg1_fresh['report_ref']}/correct",
        json=field_api.body(
            leg1_fresh["write_context"],
            {"original_revision_ref": leg1_fresh["revision_ref"], "actual_start": "2026-09-07T09:00:00",
             "reason": "误改总体发出", "declared_operator": "物流员"},
        ),
    )
    assert bad_start.status_code == 409
    assert {c["code"] for c in bad_start.get_json()["error"]["conflicts"]} == {
        "adopted_execution_basis_changed", "adopted_actual_period_changed",
    }
    bad_end = field_api.client.post(
        f"{EXEC_BASE}/reports/{leg2_fresh['report_ref']}/correct",
        json=field_api.body(
            leg2_fresh["write_context"],
            {"original_revision_ref": leg2_fresh["revision_ref"], "actual_end": "2026-09-09T17:00:00",
             "reason": "误改总体回厂", "declared_operator": "物流员"},
        ),
    )
    assert bad_end.status_code == 409
    assert {c["code"] for c in bad_end.get_json()["error"]["conflicts"]} == {"adopted_actual_period_changed"}
    assert all_rows(case.conn) == before


def test_adopted_merged_external_derived_row_rejects_period_drift_and_allows_full_void(trial_case, monkeypatch):
    """已采用合并外协组的 group_actual_derived 派生行：本版补录同周期报工后，改偏起止 409 拒绝、整单撤销退回无报工派生状态 200 放行；
    若分两段补录后只撤首段致残留首开偏离已采用组周期，预览同样阻断。"""
    from tests.workbench.trial_support import record_template_births, settle_part_template, sync_operations

    case = trial_case
    case.conn.execute("UPDATE OpTypes SET category='both' WHERE op_type_id='T1'")
    case.conn.execute("INSERT INTO Suppliers(supplier_id,name) VALUES ('S1','外协厂')")
    case.conn.execute("INSERT INTO WorkbenchSupplierOpTypes(supplier_id,op_type_id) VALUES ('S1','T1')")
    case.conn.execute(
        "INSERT INTO ExternalGroups(group_id,part_no,start_seq,end_seq,merge_mode,total_us,supplier_id) "
        "VALUES ('G_ADOPT','P1',2,3,'merged',86400000000,'S1')"
    )
    case.conn.execute(
        "INSERT INTO PartOperations(part_no,seq,op_type_id,op_type_name,source,setup_us,unit_us) "
        "VALUES ('P1',1,'T1','Turning','internal',0,3600000000)"
    )
    for seq in (2, 3):
        case.conn.execute(
            "INSERT INTO PartOperations(part_no,seq,op_type_id,op_type_name,source,supplier_id,ext_group_id,setup_us,unit_us) "
            "VALUES ('P1',?,'T1','Turning','external','S1','G_ADOPT',0,0)",
            (seq,),
        )
    settle_part_template(case.conn)
    record_template_births(case.conn, "B1")
    op1, op2, op3 = sync_operations(case, "B1", "adopted-merged-sync-01")
    case.conn.commit()

    now = [datetime(2026, 9, 11, 18, 0)]
    _, field_api = sync_clocks(case, monkeypatch, now)
    m1_ref, o1_ref = case.ref("machine", "M1"), case.ref("operator", "O1")

    v1 = _a14_run_and_adopt(case, ("B1",), now=now[0], start_date="2026-09-09", end_date="2026-09-14", key_prefix="mrg-v1")
    cycle_start, cycle_end = "2026-09-09T11:00:00", "2026-09-10T10:30:00"
    assert field_api.create(
        {"actual_start": "2026-09-09T08:00:00", "actual_end": "2026-09-09T11:00:00",
         "completed_quantity": 3, "effective_processing_hours": 3.0,
         "actual_machine_ref": m1_ref, "actual_operator_ref": o1_ref, "declared_operator": "班长"},
        _a14_field_task(field_api, case.task(v1["version"], op1)),
    )["result"] == "committed"
    # 版前仅第 2 道按周期报齐，第 3 道无报工。
    assert field_api.create(
        {"actual_start": cycle_start, "actual_end": cycle_end, "completed_quantity": 3, "declared_operator": "物流员"},
        _a14_field_task(field_api, case.task(v1["version"], op2)),
    )["result"] == "committed"

    v2 = _a14_run_and_adopt(case, ("B1",), now=now[0], start_date="2026-09-09", end_date="2026-09-14", key_prefix="mrg-v2")
    op2_row = case.conn.execute(
        "SELECT basis_kind, retention_reason FROM Schedule WHERE version=? AND op_id=?", (v2["version"], op2)
    ).fetchone()
    op3_row = case.conn.execute(
        "SELECT basis_kind, retention_reason FROM Schedule WHERE version=? AND op_id=?", (v2["version"], op3)
    ).fetchone()
    assert tuple(op2_row) == ("execution_seed", "report_protected")
    assert tuple(op3_row) == ("group_actual_derived", "group_derived")

    # 本版给派生行 op3 补录同周期报工 R_25。
    t3_v2 = case.task(v2["version"], op3)
    assert field_api.create(
        {"actual_start": cycle_start, "actual_end": cycle_end, "completed_quantity": 3, "declared_operator": "物流员"},
        _a14_field_task(field_api, t3_v2),
    )["result"] == "committed"
    r25 = _a14_field_task(field_api, t3_v2)["execution"]["reports"][0]
    assert r25["recorded_against_plan_ref"] == case.plan_ref(v2["version"])

    # 1. 更正 R_25 偏离已采用组周期 -> 不能被 _cycle_blocker 放过，直接 409 拒绝且零写入。
    before = all_rows(case.conn)
    drift = field_api.client.post(
        f"{EXEC_BASE}/reports/{r25['report_ref']}/correct",
        json=field_api.body(
            r25["write_context"],
            {"original_revision_ref": r25["revision_ref"], "actual_start": "2026-09-09T11:30:00",
             "reason": "单改派生行开工", "declared_operator": "物流员"},
        ),
    )
    assert drift.status_code == 409
    assert drift.get_json()["error"]["code"] == "constraint_conflict"
    assert all_rows(case.conn) == before

    # 2. 整单撤销 R_25 退回无报工派生状态 -> 允许且零提醒。
    void_payload = {"original_revision_ref": r25["revision_ref"], "reason": "撤回本版派生行补录", "declared_operator": "物流员"}
    vprev = success(field_api.client.post(f"{EXEC_BASE}/reports/{r25['report_ref']}/void-preview", json={"input": void_payload}))["data"]
    assert vprev["can_confirm"] is True and vprev["downstream_impacts"] == [] and vprev["warnings"] == []
    assert success(field_api.client.post(
        f"{EXEC_BASE}/reports/{r25['report_ref']}/void",
        json=field_api.body(vprev["write_context"], void_payload),
    ))["result"] == "committed"
    assert _a14_field_task(field_api, t3_v2)["execution"]["execution_state"] == "unreported"

    # 3. 分两段补录到 op3 后只撤销首段导致残留首开偏离已采用组周期 -> 预览阻断（adopted_actual_period_changed）。
    assert field_api.create(
        {"actual_start": cycle_start, "actual_end": "2026-09-09T18:00:00", "completed_quantity": 1, "declared_operator": "物流员"},
        _a14_field_task(field_api, t3_v2),
    )["result"] == "committed"
    assert field_api.create(
        {"actual_start": "2026-09-09T18:00:00", "actual_end": cycle_end, "completed_quantity": 2, "declared_operator": "物流员"},
        _a14_field_task(field_api, t3_v2),
    )["result"] == "committed"
    r25a = _a14_field_task(field_api, t3_v2)["execution"]["reports"][0]
    partial_prev = success(field_api.client.post(
        f"{EXEC_BASE}/reports/{r25a['report_ref']}/void-preview",
        json={"input": {"original_revision_ref": r25a["revision_ref"], "reason": "仅撤首段", "declared_operator": "物流员"}},
    ))["data"]
    assert partial_prev["can_confirm"] is False
    assert {item["code"] for item in partial_prev["downstream_impacts"]} == {"adopted_actual_period_changed"}
    assert partial_prev["warnings"] == []


def test_batch_pin_actions_endpoint_batch_eligibility_sql_budget_and_validation(ledger_case):
    """Wave 2：POST /entities/batch/pin-actions 轻量批量点查覆盖在计划/不在计划/开放暂停/撤出已钉/已删省略，再多点 6 个
    在计划的普通批次读语句也不增加，并严守参数校验。"""
    case, conn = ledger_case, ledger_case.conn
    conn.execute(
        "INSERT INTO Batches(batch_id,part_no,quantity) VALUES "
        "('B_UNSCHED','P1',5),('B_PAUSED','P1',5),('B_WD_PIN','P1',5)"
    )
    op_paused = case.op("OP_PAUSED", batch="B_PAUSED")
    op_wd = case.op("OP_WD", batch="B_WD_PIN")
    normal_batches = [f"B_NORMAL_{index}" for index in range(6)]
    normal_ops = []
    for batch_id in normal_batches:
        conn.execute("INSERT INTO Batches(batch_id,part_no,quantity) VALUES (?,'P1',5)", (batch_id,))
        normal_ops.append(case.op("OP_" + batch_id, batch=batch_id))
    conn.commit()
    case.plan(2, [case.op_id, op_paused, op_wd, *normal_ops])

    clock = [NOW]
    client = _make_client(case, clock)
    b1_ref = case.ref("batch", "B1")
    unsched_ref = case.ref("batch", "B_UNSCHED")
    paused_ref = case.ref("batch", "B_PAUSED")
    wd_pin_ref = case.ref("batch", "B_WD_PIN")
    deleted_ref = "e" * 48
    normal_refs = [case.ref("batch", batch_id) for batch_id in normal_batches]

    # 1. 给 B_PAUSED 登记开放暂停；钉死 B_WD_PIN 后再撤出（形成撤出已钉批，仍可解钉）
    case.command("create", case.task(2, op_paused), case.values(1))
    pause_resp = _cmd(
        client,
        f"{EXEC_BASE}/operations/{_op_ref(conn, op_paused)}/pause",
        {"reason": "让机", "declared_operator": "调度员"},
        "pin-act-pause-1",
    )
    assert pause_resp.status_code == 200, pause_resp.get_json()
    pin_wd = _cmd(client, f"{BATCH_BASE}/{wd_pin_ref}/pin", {"pinned": True}, "pin-act-wd-0001")
    assert pin_wd.status_code == 200, pin_wd.get_json()
    withdraw_batch(conn, "B_WD_PIN")

    def pin_actions(batch_refs):
        sqls = []
        conn.set_trace_callback(sqls.append)
        try:
            resp = client.post(f"{BATCH_BASE}/pin-actions", json={"batch_refs": batch_refs})
        finally:
            conn.set_trace_callback(None)
        assert resp.status_code == 200, resp.get_json()
        items = {row["ref"]: row for row in resp.get_json()["data"]["items"]}
        return items, [s for s in sqls if s.lstrip().upper().startswith("SELECT")]

    # 2. 一次批量点查校验 5 类状态；再多点 6 个在计划的普通批次，读语句条数不变。
    mixed_refs = [b1_ref, unsched_ref, paused_ref, wd_pin_ref, deleted_ref]
    items, selects = pin_actions(mixed_refs)
    more_items, more_selects = pin_actions(mixed_refs + normal_refs)
    assert selects and len(more_selects) == len(selects), (selects, more_selects)
    assert set(more_items) == set(items) | set(normal_refs)
    for ref in normal_refs:
        assert more_items[ref]["pinned"] is False
        assert more_items[ref]["pin_action"] == {"allowed": True, "reason_code": None, "reason": ""}

    assert set(items) == {b1_ref, unsched_ref, paused_ref, wd_pin_ref}
    assert deleted_ref not in items

    assert items[b1_ref]["pinned"] is False
    assert items[b1_ref]["pin_action"] == {"allowed": True, "reason_code": None, "reason": ""}

    assert items[unsched_ref]["pinned"] is False
    assert items[unsched_ref]["pin_action"]["allowed"] is False
    assert items[unsched_ref]["pin_action"]["reason_code"] == "not_in_plan"
    assert items[unsched_ref]["pin_action"]["reason"]

    assert items[paused_ref]["pinned"] is False
    assert items[paused_ref]["pin_action"]["allowed"] is False
    assert items[paused_ref]["pin_action"]["reason_code"] == "operation_paused"
    assert "暂停" in items[paused_ref]["pin_action"]["reason"]

    assert items[wd_pin_ref]["pinned"] is True
    assert items[wd_pin_ref]["pin_action"] == {"allowed": True, "reason_code": None, "reason": ""}

    # 3. 空列表返回空结果
    empty_resp = client.post(f"{BATCH_BASE}/pin-actions", json={"batch_refs": []})
    assert empty_resp.status_code == 200 and empty_resp.get_json()["data"]["items"] == []

    # 4. 准入边界校验：超上限 >100、非列表、非法 ref、缺键
    too_many = [f"{i:048x}" for i in range(101)]
    assert_error(client.post(f"{BATCH_BASE}/pin-actions", json={"batch_refs": too_many}), "invalid_input", 400)
    assert_error(client.post(f"{BATCH_BASE}/pin-actions", json={"batch_refs": "bad"}), "invalid_input", 400)
    assert_error(client.post(f"{BATCH_BASE}/pin-actions", json={"batch_refs": ["not-a-ref"]}), "invalid_input", 400)
    assert_error(client.post(f"{BATCH_BASE}/pin-actions", json={}), "invalid_input", 400)


def test_report_after_candidate_overlapping_pinned_seed_rejects_adoption_as_disposition_mismatch(candidate_case):
    """钉死批次 B1 的原安排在候选里按 batch_pinned 原样保留在 M1/O1；候选生成后，经公开报工给同底盘（本次排产闭包内）
    B2 的工序新增一条压在该时段、同设备同人员上的完工报工：采用预览与持旧票采用都以 candidate_disposition_mismatch
    拒绝，正式计划不出新版本。"""
    case = candidate_case
    case.batch("B2", quantity=1)
    b2_op = case.operation("B2", seq=1, machine_id="M1", operator_id="O1", unit_us=HOUR_US)
    case.conn.commit()
    settings = case.settings("B1", "B2", start_date="2026-09-09", end_date="2026-09-20")

    _, v1_cand = run_public(case, settings, now=datetime(2026, 9, 9, 7, 0), run_key="pin-overlap-run-v1-0001")
    v1 = adopt_public(case, v1_cand, now=datetime(2026, 9, 9, 7, 0), adopt_key="pin-overlap-adopt-v1-01")["version"]
    pinned_start, pinned_end = case.conn.execute(
        "SELECT start_time, end_time FROM Schedule WHERE version=? AND op_id=?", (v1, case.op_id)
    ).fetchone()
    client = _make_client(case, [datetime(2026, 9, 9, 7, 10)])
    pin_resp = _cmd(client, f"{BATCH_BASE}/{case.ref('batch', 'B1')}/pin", {"pinned": True}, "pin-overlap-b1-01")
    assert pin_resp.status_code == 200 and pin_resp.get_json()["result"] == "committed", pin_resp.get_json()

    _, cand_ref = run_public(case, settings, now=datetime(2026, 9, 9, 7, 30), run_key="pin-overlap-run-cand-01")
    tasks = {
        row["op_id"]: tuple(row)[1:]
        for row in case.conn.execute(
            "SELECT op_id, machine_id, operator_id, start_us, end_us, retention_reason "
            "FROM WorkbenchRunCandidateTasks WHERE candidate_ref=?",
            (cand_ref,),
        )
    }
    # 候选里 B1-1 原样保留 v1 的 M1/O1 时段；B2-1 同在本次排产闭包内。
    assert tasks[case.op_id] == (
        "M1", "O1",
        datetime_to_us(datetime.fromisoformat(pinned_start)), datetime_to_us(datetime.fromisoformat(pinned_end)),
        "batch_pinned",
    ), tasks
    assert b2_op in tasks, tasks
    adopter = cand_adoption_service(case.conn)
    before = adopter.preview(cand_ref)
    assert before["validation"]["can_adopt"] is True, before
    token = before["write_context"]["write_token"]

    created = case.command("create", case.task(v1, b2_op), {
        "actual_start": pinned_start, "actual_end": pinned_end,
        "completed_quantity": 1, "effective_processing_hours": 0.75,
        "actual_machine_ref": case.ref("machine", "M1"), "actual_operator_ref": case.ref("operator", "O1"),
    })
    assert created["result"] == "committed", created

    blocked = adopter.preview(cand_ref)
    assert blocked["validation"]["can_adopt"] is False, blocked
    assert [item["code"] for item in blocked["validation"]["issues"]] == ["candidate_disposition_mismatch"]
    with pytest.raises(WorkbenchCommandRejected) as exc:
        adopter.adopt(cand_ref, token, "pin-overlap-adopt-cand-1", CAND_INTENT)
    assert exc.value.code == "candidate_disposition_mismatch"
    assert case.conn.execute("SELECT MAX(version) FROM ScheduleHistory").fetchone()[0] == v1
