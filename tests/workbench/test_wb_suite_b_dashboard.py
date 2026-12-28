"""Domain B 收口套件（值班台/看板与交付投影域）：覆盖值班台列表/明细/跟进状态流转与回退原因拦截/
历史记录/幂等重放/快照漂移、值班台分析各分栏分页与口径一致、外协与缺料/停机异常聚合、
以及交期判定位与交付投影（DeliveryRequest）解析矩阵/拖期换算/保存行前后对比契约。"""

from __future__ import annotations

import re
from contextlib import closing, contextmanager
from datetime import datetime
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Tuple

import pytest
from flask import g

from core.infrastructure.kernel_session import default_kernel_session
from core.models.batch import parse_stored_due_date
from core.models.duration import us_to_hours
from core.services.workbench.facts.delay_diagnosis_copy import build_non_kernel_diagnosis
from core.services.workbench.facts.delivery_projection import (
    DeliveryBatch,
    DeliveryRequest,
    DeliveryTask,
    delivery_summary,
    empty_delivery_summary,
)
from core.shared.local_datetime import datetime_to_us
from core.shared.refs import new_ref
from data.repositories.workbench_execution_repo import WorkbenchExecutionRepository
from tests._support.schema_template import clone_schema_db
from tests._support.sqlite_connection import open_test_connection
from tests.workbench.wb_catalog_support import publish_official_plan
from tests.workbench.wb_web_api_support import seeded_db_path as seeded_db_path
from tests.workbench.wb_web_api_support import seeded_env as seeded_env
from web.read_cache import get_read_cache
from web.routes.workbench import dashboard as dashboard_route
from web.routes.workbench import dashboard_analysis as analysis_route
from web.routes.workbench.read_budget import PLAN_READ_SLOTS
from web.runtime_host import install_wall_clock

ROOT = "/api/workbench/v1/dashboard"
STAMP = "2026-09-08 12:00:00"
ANALYSIS_CLOCK = datetime(2026, 9, 9, 9, 30)


def _assert_actual_risk_codes(data: Dict[str, Any]) -> None:
    assert data["pagination"]["totals"]["execution"] == 2
    tasks = data["tasks"]
    executions = data["execution"]
    assert len(tasks) == 2 and len(executions) == 2
    tasks_by_key = {(task["batch_ref"], task["task_ref"]): task for task in tasks}
    exec_by_key = {(row["batch_ref"], row["source"]["task_ref"]): row["source"] for row in executions}
    assert len(tasks_by_key) == 2 and set(exec_by_key) == set(tasks_by_key)
    state_by_batch = {
        task["batch_id"]: (
            exec_by_key[key]["execution_state"],
            exec_by_key[key]["risk_codes"],
            exec_by_key[key]["report_refs"],
        )
        for key, task in tasks_by_key.items()
    }
    assert state_by_batch == {
        "DB1": ("unreported", ["feedback_pending"], []),
        "DB-NODUE": ("unreported", [], []),
    }


@pytest.fixture(scope="module")
def seeded_db(tmp_path_factory: pytest.TempPathFactory) -> Tuple[Path, Tuple[()]]:
    path = clone_schema_db(tmp_path_factory.mktemp("seed") / "template.db")
    with closing(open_test_connection(str(path))) as conn:
        conn.execute("BEGIN")
        conn.execute(
            "INSERT INTO OpTypes(op_type_id, name, category, remark, created_at) VALUES ('DT1', '车削', 'internal', '', ?)",
            (STAMP,),
        )
        conn.execute(
            "INSERT INTO Machines(machine_id, name, category, status, remark, created_at, updated_at) "
            "VALUES ('DM1', '数控车1', 'precision', 'active', '', ?, ?)",
            (STAMP, STAMP),
        )
        conn.execute("INSERT INTO MachineOpTypes(machine_id, op_type_id) VALUES ('DM1', 'DT1')")
        conn.execute(
            "INSERT INTO Operators(operator_id, name, status, max_concurrent_machines, remark, created_at, updated_at) "
            "VALUES ('DO1', '李工', 'active', 1, '', ?, ?)",
            (STAMP, STAMP),
        )
        conn.execute(
            "INSERT INTO OperatorMachine(id, operator_id, machine_id, skill_level, is_primary, created_at) "
            "VALUES (11, 'DO1', 'DM1', 'expert', 'yes', ?)",
            (STAMP,),
        )
        conn.execute(
            "INSERT INTO Parts(part_no, part_name, route_raw, route_parsed, remark, "
            "route_confirmed_at, source_confirmed_at, hours_confirmed_at, created_at, updated_at) "
            "VALUES ('DP1', '齿轮', '车削', 'yes', '', ?, ?, ?, ?, ?)",
            (STAMP, STAMP, STAMP, STAMP, STAMP),
        )
        conn.execute(
            "INSERT INTO Batches(batch_id, part_no, part_name, quantity, due_date, priority, ready_status, "
            "remark, pinned, created_at, updated_at) VALUES "
            "('DB1', 'DP1', '齿轮', 4, '2026-09-08', 'urgent', 'no', '', 0, ?, ?), "
            "('DB-NODUE', 'DP1', '齿轮', 2, '9999-12-31', 'normal', 'yes', '', 0, ?, ?)",
            (STAMP, STAMP, STAMP, STAMP),
        )
        conn.execute(
            "INSERT INTO BatchOperations(id, op_code, batch_id, seq, op_type_id, op_type_name, source, "
            "machine_id, operator_id, setup_us, unit_us, created_at) VALUES "
            "(31, 'DOP1', 'DB1', 1, 'DT1', '车削', 'internal', 'DM1', 'DO1', 0, 1800000000, ?), "
            "(32, 'DOP2', 'DB-NODUE', 1, 'DT1', '车削', 'internal', 'DM1', 'DO1', 0, 1800000000, ?)",
            (STAMP, STAMP),
        )
        conn.execute(
            "INSERT INTO Materials(material_id, name, unit, stock_qty, status, created_at) "
            "VALUES ('DMAT', '圆钢', 'kg', 900, 'active', ?)",
            (STAMP,),
        )
        conn.execute(
            "INSERT INTO BatchMaterials(id, batch_id, material_id, required_micro, available_micro, ready_status, "
            "reviewed_batch_quantity, quantity_review_required) VALUES (51, 'DB1', 'DMAT', 10000000, 2000000, 'no', NULL, 0)"
        )
        conn.execute(
            "INSERT INTO MachineDowntimes(id, downtime_ref, machine_id, start_time, end_time, "
            "start_us, end_us, reason_code, reason_detail, status, created_at, updated_at) "
            "VALUES (61, ?, 'DM1', '2026-09-09 09:00:00', '2026-09-09 11:00:00', ?, ?, 'maintenance', '保养', 'active', ?, ?)",
            (
                new_ref(),
                datetime_to_us(datetime(2026, 9, 9, 9)),
                datetime_to_us(datetime(2026, 9, 9, 11)),
                STAMP,
                STAMP,
            ),
        )
        # 写入一个正式计划版本 v1 包含 DB1（已超交期且重叠停机）与 DB-NODUE（未指定交期）
        publish_official_plan(
            conn,
            1,
            [
                {
                    "op_id": 31,
                    "machine_id": "DM1",
                    "operator_id": "DO1",
                    "start_time": "2026-09-09T08:00:00",
                    "end_time": "2026-09-09T10:00:00",
                },
                {
                    "op_id": 32,
                    "machine_id": "DM1",
                    "operator_id": "DO1",
                    "start_time": "2026-09-09T10:00:00",
                    "end_time": "2026-09-09T12:00:00",
                },
            ],
            adopted_at="2026-09-08T12:00:00",
        )
        assert not conn.execute("PRAGMA foreign_key_check").fetchall()
        conn.commit()
    return path, ()


def _expected_basis(item: Dict[str, Any]) -> Dict[str, Any]:
    return {
        "expected_handling_revision": item["handling_revision"],
        "expected_source_state": item["source_state"],
        "expected_risk_code": item["risk"]["code"],
        "expected_source_digest": item["source_digest"],
    }


def _transition(
    client: Any,
    item_ref: str,
    basis: Dict[str, Any],
    key: str,
    target_status: str,
    action: str,
    remark: Optional[str],
) -> Any:
    return client.post(
        f"{ROOT}/items/{item_ref}/transition",
        json={
            "request_key": key,
            "input": {
                **basis,
                "target_status": target_status,
                "owner": "调度员",
                "deadline": "2026-09-12",
                "action": action,
                "remark": remark,
            },
        },
    )


def test_dashboard_list_detail_transition_backward_guard_and_history(env: Tuple[Any, Path]) -> None:
    client, _ = env
    listed = client.get(ROOT)
    assert listed.status_code == 200, listed.get_json()
    ljson = listed.get_json()
    assert set(ljson["meta"]) == {"as_of"}
    items = ljson["data"]["items"]
    assert len(items) >= 1 and "delivery" in {item["category"] for item in items}

    item = next(row for row in items if row["category"] == "delivery")
    item_ref = item["item_ref"]
    assert re.fullmatch(r"^(delivery|material|actual|downtime|external)-[0-9a-f]{48}$", item_ref)
    url = f"{ROOT}/items/{item_ref}"

    # 无状态详情直读 200
    detail_resp = client.get(url)
    assert detail_resp.status_code == 200, detail_resp.get_json()
    assert set(detail_resp.get_json()["meta"]) == {"as_of"}

    # 前进到 following（允许不填 remark），旧基线再提交 409 stale_write
    basis1 = _expected_basis(item)
    fwd = _transition(client, item_ref, basis1, "wb-suite-b-dash-fwd-0001", "following", "核对进度", None)
    assert fwd.status_code == 200 and fwd.get_json()["result"] == "committed"
    stale_fwd = _transition(client, item_ref, basis1, "wb-suite-b-dash-fwd-0002", "following", "核对进度", None)
    assert stale_fwd.status_code == 409 and stale_fwd.get_json()["error"]["code"] == "stale_write"

    # 状态变化后详情直读反映最新状态；继续前进到 awaiting_verification，空原因回退被 422 拦截，填原因后允许回退
    fresh = client.get(ROOT).get_json()
    fresh_item = next(row for row in fresh["data"]["items"] if row["item_ref"] == item_ref)
    assert fresh_item["handling"]["status"] == "following"
    assert client.get(url).get_json()["data"]["item"]["handling"]["status"] == "following"

    res = _transition(
        client,
        item_ref,
        _expected_basis(fresh_item),
        "wb-suite-b-dash-res-0001",
        "awaiting_verification",
        "已协调",
        "完成",
    )
    assert res.status_code == 200, res.get_json()

    res_item = next(row for row in client.get(ROOT).get_json()["data"]["items"] if row["item_ref"] == item_ref)
    res_basis = _expected_basis(res_item)
    bad_back = _transition(client, item_ref, res_basis, "wb-suite-b-dash-back-bad", "following", "重查", "   ")
    assert bad_back.status_code == 422 and bad_back.get_json()["error"]["code"] == "invalid_input"
    ok_back = _transition(client, item_ref, res_basis, "wb-suite-b-dash-back-ok1", "following", "重查", "客户复核")
    assert ok_back.status_code == 200, ok_back.get_json()

    hist = client.get(url + "/history")
    assert hist.status_code == 200 and len(hist.get_json()["data"]["history"]["items"]) == 3


def test_dashboard_live_delivery_risks_match_overdue_and_keep_guard_stable(env: Tuple[Any, Path]) -> None:
    """B03：改期新增超期（无 identity_missing）、实绩提前/晚完工、待料过交期 unscheduled_overdue 跨秒稳定处置与超期报表同源。"""
    from tests.workbench.wb_catalog_support import LedgerCase
    from tests.workbench.wb_web_api_support import withdraw_batch

    client, db_path = env
    clock = [datetime(2026, 9, 10, 10, 0, 0)]
    install_wall_clock(client.application, lambda: clock[0])

    # 1) 活表把 DB-NODUE 交期改为 2026-09-08：值班台实时新增 DB-NODUE 预计超期（不报 identity_missing），
    # 发布交付分析仍保留归档未指定交期（due_state == "unspecified"）。
    with closing(open_test_connection(str(db_path))) as conn:
        conn.execute("UPDATE Batches SET due_date='2026-09-08' WHERE batch_id='DB-NODUE'")
        conn.commit()
    resp = client.get(ROOT, query_string={"category": "delivery"})
    assert resp.status_code == 200, resp.get_json()
    ddata = resp.get_json()["data"]
    assert ddata["categories"]["delivery"]["risk_count"] == 2
    by_batch = {item["source"]["evaluation"]["batch_id"]: item for item in ddata["items"]}
    assert (
        by_batch["DB-NODUE"]["risk"]["code"] == "planned_overdue"
        and by_batch["DB-NODUE"]["delay_diagnosis"]["kind"] == "planned_overdue"
    )
    analysis_del = client.get(f"{ROOT}/analysis", query_string={"section": "delivery"}).get_json()["data"]
    archived_nodue = next(r for r in analysis_del["deliveries"] if r["batch_id"] == "DB-NODUE")
    assert archived_nodue["due_state"] == "unspecified" and archived_nodue["risk"] == "not_applicable"

    # 2) DB-NODUE 报工提前完工 -> 实时解除超期；DB1 报工晚完工 -> 切换为 actual_overdue。
    with closing(open_test_connection(str(db_path))) as conn:
        case = LedgerCase(conn)
        dm1_ref, do1_ref = case.ref("machine", "DM1"), case.ref("operator", "DO1")
        for op_id, a_start, a_end, qty, hrs in (
            (32, "2026-09-08T15:00:00", "2026-09-08T17:00:00", 2, 1.0),
            (31, "2026-09-09T08:00:00", "2026-09-09T11:00:00", 4, 2.0),
        ):
            case.command(
                "create",
                case.task(1, op_id),
                {
                    "actual_start": a_start,
                    "actual_end": a_end,
                    "completed_quantity": qty,
                    "effective_processing_hours": hrs,
                    "actual_machine_ref": dm1_ref,
                    "actual_operator_ref": do1_ref,
                    "declared_operator": "李工",
                    "remark": "",
                },
            )
        db1_ref = case.ref("batch", "DB1")
    resp2 = client.get(ROOT, query_string={"category": "delivery"}).get_json()
    by_batch2 = {item["source"]["evaluation"]["batch_id"]: item for item in resp2["data"]["items"]}
    assert (
        set(by_batch2) == {"DB1"}
        and by_batch2["DB1"]["risk"]["code"] == "actual_overdue"
        and by_batch2["DB1"]["delay_diagnosis"]["kind"] == "actual_overdue"
    )
    detail1 = client.get(
        f"{ROOT}/items/{by_batch2['DB1']['item_ref']}",
        query_string={"category": "delivery"},
    ).get_json()["data"]["item"]
    assert detail1["risk"]["code"] == "actual_overdue" and detail1["delay_diagnosis"]["kind"] == "actual_overdue"

    # 3) 通过真实 publish_official_plan(..., deferred_op_ids=(33,)) 发布含待料未排批次 DB3 的 v2：
    # 核 deferred_operation_count=1、未过交期判 delivery_unknown、过交期判 unscheduled_overdue 并按永久编号对账超期报表，
    # 跨 2 分钟挂钟处置 200（_guard 不含挂钟）、改期后旧票 409、撤出后退出当前风险。
    with closing(open_test_connection(str(db_path))) as conn:
        conn.execute(
            "INSERT INTO Batches(batch_id,part_no,part_name,quantity,due_date,priority,ready_status,created_at,updated_at) "
            "VALUES ('DB3','DP1','齿轮',5,'2026-09-08','normal','no',?,?)",
            (STAMP, STAMP),
        )
        conn.execute(
            "INSERT INTO BatchOperations(id,op_code,batch_id,seq,op_type_id,op_type_name,source,setup_us,unit_us) "
            "VALUES (33,'DB3_01','DB3',1,'DT1','车削','internal',0,3600000000)"
        )
        publish_official_plan(
            conn,
            2,
            [
                {
                    "op_id": 31,
                    "machine_id": "DM1",
                    "operator_id": "DO1",
                    "start_time": "2026-09-09T08:00:00",
                    "end_time": "2026-09-09T10:00:00",
                },
                {
                    "op_id": 32,
                    "machine_id": "DM1",
                    "operator_id": "DO1",
                    "start_time": "2026-09-09T10:00:00",
                    "end_time": "2026-09-09T12:00:00",
                },
            ],
            deferred_op_ids=(33,),
        )
        db3_ref = conn.execute(
            "SELECT ref FROM WorkbenchEntityRefs WHERE kind='batch' AND entity_key='DB3' AND active=1"
        ).fetchone()[0]
        conn.commit()

    clock[0] = datetime(2026, 9, 8, 12, 0, 0)
    before_due = client.get(ROOT, query_string={"category": "delivery"}).get_json()["data"]
    assert before_due["categories"]["delivery"]["unknown_count"] == 1
    assert any(gap["source_ref"] == db3_ref for gap in before_due["categories"]["delivery"]["evaluation_gaps"])

    clock[0] = datetime(2026, 9, 10, 10, 0, 0)
    past_due = client.get(ROOT, query_string={"category": "delivery"}).get_json()["data"]
    db3_item = next(row for row in past_due["items"] if row["source"]["batch_ref"] == db3_ref)
    assert (
        db3_item["risk"]["code"] == "unscheduled_overdue"
        and db3_item["delay_diagnosis"]["kind"] == "unscheduled_overdue"
    )
    assert db3_item["source"]["evaluation"]["deferred_operation_count"] == 1
    overdue_rows = client.get("/api/workbench/v1/reports/overdue").get_json()["data"]["rows"]
    overdue_by_ref = {r["batch_ref"]: r["delay_diagnosis"]["kind"] for r in overdue_rows}
    assert overdue_by_ref == {db1_ref: "actual_overdue", db3_ref: "unscheduled_overdue"}

    # 挂钟推进 2 分钟后用原基线提交处置必须成功（零挂钟进 _guard）
    clock[0] = datetime(2026, 9, 10, 10, 2, 0)
    save_ok = _transition(
        client,
        db3_item["item_ref"],
        _expected_basis(db3_item),
        "wb-b03-unsched-0001",
        "following",
        "催料",
        None,
    )
    assert save_ok.status_code == 200 and save_ok.get_json()["result"] == "committed"

    # 改活表交期后旧基线必须报 409 stale_write
    fresh_db3 = next(
        row
        for row in client.get(ROOT, query_string={"category": "delivery"}).get_json()["data"]["items"]
        if row["source"]["batch_ref"] == db3_ref
    )
    with closing(open_test_connection(str(db_path))) as conn:
        conn.execute("UPDATE Batches SET due_date='2026-09-07' WHERE batch_id='DB3'")
        conn.commit()
    stale_save = _transition(
        client,
        db3_item["item_ref"],
        _expected_basis(fresh_db3),
        "wb-b03-unsched-0002",
        "awaiting_verification",
        "复核",
        "改期",
    )
    assert stale_save.status_code == 409

    # 撤出 DB3 后退出当前交期风险，保留处置项为 not_currently_evaluated
    with closing(open_test_connection(str(db_path))) as conn:
        withdraw_batch(conn, "DB3")
        conn.commit()
    after_wd = client.get(ROOT, query_string={"category": "delivery"}).get_json()["data"]
    assert after_wd["categories"]["delivery"]["known_risk_count"] == 1
    wd_item = next(row for row in after_wd["items"] if row["item_ref"] == db3_item["item_ref"])
    assert wd_item["source_state"] == "not_currently_evaluated"


def test_dashboard_analysis_sections_stateless_reads_and_plan_ref_stale(env: Tuple[Any, Path]) -> None:
    client, db_path = env
    install_wall_clock(client.application, lambda: ANALYSIS_CLOCK)
    current_plan_ref: Optional[str] = None
    for section in ("delivery", "timeline", "actual", "material", "pressure"):
        resp = client.get(
            f"{ROOT}/analysis",
            query_string={"section": section, "page": 1, "size": 10},
        )
        assert resp.status_code == 200, (section, resp.get_json())
        body = resp.get_json()
        assert body["ok"] is True and set(body["meta"]) == {"as_of"}
        current_plan_ref = body["data"]["plan"]["plan_ref"]
        if section == "delivery":
            deliveries = {row["batch_id"]: row for row in body["data"]["deliveries"]}
            assert set(deliveries) == {"DB1", "DB-NODUE"}
            assert (deliveries["DB1"]["risk"], deliveries["DB1"]["delay_hours"]) == ("overdue", 10.0)
            assert (deliveries["DB-NODUE"]["risk"], deliveries["DB-NODUE"]["delay_hours"]) == (
                "not_applicable",
                None,
            )
        if section == "actual":
            _assert_actual_risk_codes(body["data"])
        reread = client.get(
            f"{ROOT}/analysis",
            query_string={"section": section, "page": 1, "size": 10, "plan_ref": current_plan_ref},
        )
        assert reread.status_code == 200
        assert reread.get_json()["data"] == body["data"]

    # 真实部分报工后无状态直读自动刷新：DB1 从 unreported / feedback_pending / 0 条变为 partial / [] / 1 条（含本笔编号），
    # DB-NODUE 保持 unreported / [] / 0 条；携带过期 plan_ref 仍返 409 snapshot_stale。
    from tests.workbench.wb_catalog_support import LedgerCase

    with closing(open_test_connection(str(db_path))) as conn:
        case = LedgerCase(conn)
        receipt = case.command(
            "create",
            case.task(1, 31),
            {
                "actual_start": "2026-09-09T08:05:00",
                "actual_end": "2026-09-09T08:35:00",
                "completed_quantity": 1,
                "effective_processing_hours": 0.5,
                "actual_machine_ref": case.ref("machine", "DM1"),
                "actual_operator_ref": case.ref("operator", "DO1"),
                "declared_operator": "李工",
                "remark": "",
            },
        )
        assert receipt["result"] == "committed"
        report_ref = receipt["data"]["rows"][0]["report_ref"]
    refreshed = client.get(
        f"{ROOT}/analysis",
        query_string={"section": "actual", "page": 1, "size": 10},
    )
    assert refreshed.status_code == 200
    refreshed_data = refreshed.get_json()["data"]
    assert refreshed_data["pagination"]["totals"]["execution"] == 2
    refreshed_tasks = refreshed_data["tasks"]
    refreshed_execs = refreshed_data["execution"]
    assert len(refreshed_tasks) == 2 and len(refreshed_execs) == 2
    tasks_by_ref = {task["task_ref"]: task for task in refreshed_tasks}
    exec_by_ref = {row["source"]["task_ref"]: row["source"] for row in refreshed_execs}
    assert len(tasks_by_ref) == 2 and set(exec_by_ref) == set(tasks_by_ref)
    state_after = {
        task["batch_id"]: (
            exec_by_ref[ref]["execution_state"],
            exec_by_ref[ref]["risk_codes"],
            exec_by_ref[ref]["report_refs"],
        )
        for ref, task in tasks_by_ref.items()
    }
    assert state_after == {
        "DB1": ("partial", [], [report_ref]),
        "DB-NODUE": ("unreported", [], []),
    }

    stale_plan = client.get(
        f"{ROOT}/analysis",
        query_string={"section": "actual", "page": 1, "size": 10, "plan_ref": new_ref()},
    )
    assert stale_plan.status_code == 409 and stale_plan.get_json()["error"]["code"] == "snapshot_stale"


def test_dashboard_analysis_consecutive_two_jumps_same_snapshot_and_error_priority(
    env: Tuple[Any, Path], monkeypatch: pytest.MonkeyPatch
) -> None:
    """连续两次底盘版本跳变时在第二次读事务内同快照直接捕获：
    覆盖 4 个窄读分区（含 material 必须用请求 as_of 而非 _CHASSIS_EPOCH）、
    409 > 404 > 400 错误优先级、新底盘新增资源不提前 404、0 SAVEPOINT、事务内 0 Go 调用及槽/事务正常释放。"""
    client, db_path = env
    install_wall_clock(client.application, lambda: ANALYSIS_CLOCK)
    with closing(open_test_connection(str(db_path))) as writer:
        # 补齐 v1 未使用的第二台设备 DM2/人员 DO2（供新底盘新增资源验证）。
        writer.execute("BEGIN")
        writer.execute(
            "INSERT INTO Machines(machine_id, name, category, status, remark, created_at, updated_at) "
            "VALUES ('DM2', '数控车2', 'precision', 'active', '', ?, ?)",
            (STAMP, STAMP),
        )
        writer.execute("INSERT INTO MachineOpTypes(machine_id, op_type_id) VALUES ('DM2', 'DT1')")
        writer.execute(
            "INSERT INTO Operators(operator_id, name, status, max_concurrent_machines, remark, created_at, updated_at) "
            "VALUES ('DO2', '张工', 'active', 1, '', ?, ?)",
            (STAMP, STAMP),
        )
        writer.execute(
            "INSERT INTO OperatorMachine(id, operator_id, machine_id, skill_level, is_primary, created_at) "
            "VALUES (12, 'DO2', 'DM2', 'expert', 'yes', ?)",
            (STAMP,),
        )
        writer.commit()

        def add_pending() -> None:
            writer.execute("BEGIN")
            writer.execute(
                "INSERT INTO Batches(batch_id, part_no, part_name, quantity, due_date, priority, ready_status, "
                "remark, pinned, created_at, updated_at) VALUES "
                "('DB-PEND', 'DP1', '待排齿轮', 2, '2026-09-25', 'normal', 'no', '', 0, ?, ?)",
                (STAMP, STAMP),
            )
            writer.execute(
                "INSERT INTO BatchMaterials(id, batch_id, material_id, required_micro, available_micro, ready_status, "
                "reviewed_batch_quantity, quantity_review_required) VALUES (52, 'DB-PEND', 'DMAT', 10000000, 0, 'no', 2, 0)"
            )
            writer.execute(
                "INSERT INTO BatchMaterialArrivals(id, requirement_id, arrival_date, qty_micro) "
                "VALUES (71, 52, '2026-09-09', 10000000)"
            )
            writer.commit()

        dm1_ref = writer.execute(
            "SELECT ref FROM WorkbenchEntityRefs WHERE kind='machine' AND entity_key='DM1' AND active=1"
        ).fetchone()[0]
        dm2_ref = writer.execute(
            "SELECT ref FROM WorkbenchEntityRefs WHERE kind='machine' AND entity_key='DM2' AND active=1"
        ).fetchone()[0]

        bump_seq = [0]

        def bump_base() -> None:
            bump_seq[0] += 1
            writer.execute("UPDATE Batches SET remark=? WHERE batch_id='DB1'", (f"jump-{bump_seq[0]}",))
            writer.commit()

        def run_with_two_jumps(
            query_string: Dict[str, Any],
            *,
            on_second_jump: Optional[Callable[[], None]] = None,
            after_second_micro_tx: Optional[Callable[[], None]] = None,
        ):
            savepoints: List[str] = []
            go_calls_in_tx = [0]
            slot_depth = [0]
            in_chassis_fetch = [False]
            micro_revs_held: List[bool] = []
            micro_slot_entries = [0]
            in_micro = [False]
            tx_open_at_end: List[bool] = []
            traced_conns: List[Any] = []

            orig_revs = analysis_route.read_source_revisions
            orig_slot = PLAN_READ_SLOTS.slot
            orig_tx = analysis_route.TransactionManager.transaction
            orig_get_chassis = analysis_route.get_dashboard_plan_chassis
            kernel = default_kernel_session()
            orig_project = kernel.project
            chassis_calls = [0]

            def spy_revs(conn, keys):
                if in_micro[0] and slot_depth[0] > 0 and not in_chassis_fetch[0]:
                    if conn not in traced_conns:
                        traced_conns.append(conn)
                        conn.set_trace_callback(
                            lambda sql: savepoints.append(sql) if "SAVEPOINT" in sql.upper() else None
                        )
                    micro_revs_held.append(slot_depth[0] > 0)
                    if len(micro_revs_held) == 1:
                        bump_base()
                    elif len(micro_revs_held) == 2 and on_second_jump is None:
                        bump_base()
                return orig_revs(conn, keys)

            @contextmanager
            def spy_tx(self, *args, **kwargs):
                before_checks = len(micro_revs_held)
                with orig_tx(self, *args, **kwargs):
                    yield
                if before_checks == 1 and len(micro_revs_held) == 2 and after_second_micro_tx is not None:
                    after_second_micro_tx()

            @contextmanager
            def spy_slot(*args, **kwargs):
                if in_micro[0]:
                    micro_slot_entries[0] += 1
                try:
                    with orig_slot(*args, **kwargs):
                        slot_depth[0] += 1
                        try:
                            yield
                        finally:
                            slot_depth[0] -= 1
                finally:
                    if getattr(g, "db", None) is not None:
                        tx_open_at_end.append(bool(g.db.in_transaction))

            def spy_project(req):
                if getattr(g, "db", None) is not None and g.db.in_transaction:
                    go_calls_in_tx[0] += 1
                return orig_project(req)

            def spy_get_chassis(*args, **kwargs):
                in_chassis_fetch[0] = True
                try:
                    chassis = orig_get_chassis(*args, **kwargs)
                finally:
                    in_chassis_fetch[0] = False
                chassis_calls[0] += 1
                if chassis_calls[0] == 2 and on_second_jump is not None:
                    on_second_jump()
                return chassis

            with monkeypatch.context() as mp:
                mp.setattr(analysis_route, "read_source_revisions", spy_revs)
                mp.setattr(PLAN_READ_SLOTS, "slot", spy_slot)
                mp.setattr(analysis_route.TransactionManager, "transaction", spy_tx)
                mp.setattr(kernel, "project", spy_project)
                mp.setattr(analysis_route, "get_dashboard_plan_chassis", spy_get_chassis)
                in_micro[0] = True
                try:
                    resp = client.get(f"{ROOT}/analysis", query_string=query_string)
                finally:
                    in_micro[0] = False

            assert micro_revs_held == [True, True], (
                f"期望两次底盘错配检查均持有读槽，实际 micro_revs_held={micro_revs_held}"
            )
            # 不得出现第三次取槽（attempt 0 重刷底盘 1 次 + attempt 0/1 窄读各 1 次 + 初次冷缓存至多 1 次）
            assert micro_slot_entries[0] <= 4
            assert savepoints == [], f"检测到嵌套 SAVEPOINT: {savepoints}"
            assert go_calls_in_tx[0] == 0, "禁止在 SQLite 事务内调用 Go 内核"
            assert tx_open_at_end and not any(tx_open_at_end), "请求结束后存在未释放事务"
            return resp

        def assert_resource_days(
            resp: Any,
            *,
            expected_version: int,
            expected_ref: str,
            expected_label: str,
        ) -> None:
            assert resp.status_code == 200, resp.get_json()
            body = resp.get_json()
            data = body["data"]
            assert data["plan"]["version"] == expected_version
            assert len(data["resources"]) == 1
            resource = data["resources"][0]
            assert resource["kind"] == "machine"
            assert resource["resource_ref"] == expected_ref
            assert resource["label"] == expected_label
            days = resource["days"]
            assert [day["date"] for day in days] == ["2026-09-09"]
            day = days[0]
            assert day["resource_kind"] == "machine"
            assert day["resource_ref"] == expected_ref
            assert day["label"] == expected_label
            assert day["available_hours"] > 0

            # 离开双跳探针后走正常无状态窄读，核对完整资源行与整个 days 逐项一致
            normal = client.get(
                f"{ROOT}/analysis",
                query_string={
                    "section": "resource_days",
                    "resource_ref": expected_ref,
                    "page": 1,
                    "size": 10,
                },
            )
            assert normal.status_code == 200, normal.get_json()
            assert normal.get_json()["data"]["resources"] == data["resources"]

        # 1. material 分区：第二次底盘取完后才插入 DB-PEND，且第二次微读事务退出后立刻改小到料量；
        #    验证必须使用新鲜 facts 与同一读事务快照，且按固定业务时钟 as_of 读到 yes / [10.0]。
        def shrink_pending_arrival() -> None:
            writer.execute(
                "UPDATE BatchMaterialArrivals SET qty_micro = 4000000, qty_rem = 0, qty_den = 1 WHERE id = 71"
            )
            writer.commit()

        mat_resp = run_with_two_jumps(
            {"section": "material", "page": 1, "size": 10},
            on_second_jump=add_pending,
            after_second_micro_tx=shrink_pending_arrival,
        )
        assert writer.execute("SELECT qty_micro FROM BatchMaterialArrivals WHERE id = 71").fetchone()[0] == 4000000
        assert mat_resp.status_code == 200, mat_resp.get_json()
        mat_data = mat_resp.get_json()["data"]
        assert mat_data["as_of"] == "2026-09-09T09:30:00"
        assert len(mat_data["pending"]["items"]) == 1
        pend_item = mat_data["pending"]["items"][0]
        assert pend_item["batch_id"] == "DB-PEND"
        assert pend_item["ready_status"] == "yes"
        assert [row["available_quantity"] for row in pend_item["requirements"]] == [10.0]

        # 2. actual 分区：同事务复用 ExecutionLedgerService.read_snapshot() 零 SAVEPOINT，精确核对评估风险码
        act_resp = run_with_two_jumps({"section": "actual", "page": 1, "size": 10})
        assert act_resp.status_code == 200, act_resp.get_json()
        _assert_actual_risk_codes(act_resp.get_json()["data"])

        # 3. downtime 分区：复用 fresh facts 的 downtime_total 与 analysis_machines
        dt_resp = run_with_two_jumps({"section": "downtime", "page": 1, "size": 10})
        assert dt_resp.status_code == 200, dt_resp.get_json()
        dt_data = dt_resp.get_json()["data"]
        assert len(dt_data["downtimes"]) == 1 and len(dt_data["overlaps"]) == 2
        assert dt_data["pagination"]["totals"]["downtimes"] == 1
        assert dt_data["pagination"]["totals"]["overlaps"] == 2

        # 4. resource_days 分区（第 1/3 次）：v1 查 DM1，复用本次完整日历捕获并与正常窄读逐项一致
        rd_resp = run_with_two_jumps({"section": "resource_days", "resource_ref": dm1_ref, "page": 1, "size": 10})
        assert_resource_days(rd_resp, expected_version=1, expected_ref=dm1_ref, expected_label="数控车1")

        # 5. 错误优先级 409 > 404 > 400（全部在连续两次跳变回退路径下实证）
        stale_plan = run_with_two_jumps(
            {"section": "resource_days", "plan_ref": new_ref(), "resource_ref": new_ref(), "page": 999, "size": 10}
        )
        assert stale_plan.status_code == 409 and stale_plan.get_json()["error"]["code"] == "snapshot_stale"

        missing_res = run_with_two_jumps(
            {"section": "resource_days", "resource_ref": new_ref(), "page": 999, "size": 10}
        )
        assert missing_res.status_code == 404 and missing_res.get_json()["error"]["code"] == "entity_not_found"

        bad_page = run_with_two_jumps({"section": "resource_days", "resource_ref": dm1_ref, "page": 999, "size": 10})
        assert bad_page.status_code == 400 and bad_page.get_json()["error"]["code"] == "invalid_input"

        # 6. 旧底盘无 DM2、第二次跳变发布含 DM2 的 v2 新底盘：绝不按旧底盘提前 404，按新底盘 200 返回 DM2 日格
        def publish_v2_with_dm2() -> None:
            publish_official_plan(
                writer,
                2,
                [
                    {
                        "op_id": 31,
                        "machine_id": "DM2",
                        "operator_id": "DO2",
                        "start_time": "2026-09-09T08:00:00",
                        "end_time": "2026-09-09T10:00:00",
                    },
                    {
                        "op_id": 32,
                        "machine_id": "DM1",
                        "operator_id": "DO1",
                        "start_time": "2026-09-09T10:00:00",
                        "end_time": "2026-09-09T12:00:00",
                    },
                ],
            )
            writer.commit()

        # resource_days 分区（第 2/3 次）：v2 查 DM2
        new_res_resp = run_with_two_jumps(
            {"section": "resource_days", "resource_ref": dm2_ref, "page": 1, "size": 10},
            on_second_jump=publish_v2_with_dm2,
        )
        assert_resource_days(new_res_resp, expected_version=2, expected_ref=dm2_ref, expected_label="数控车2")

        # resource_days 分区（第 3/3 次）：v2 再查 DM1，彻底封死固定取首台或末台资源的变异
        v2_dm1_resp = run_with_two_jumps({"section": "resource_days", "resource_ref": dm1_ref, "page": 1, "size": 10})
        assert_resource_days(v2_dm1_resp, expected_version=2, expected_ref=dm1_ref, expected_label="数控车1")

        # 7. Liveness：连续错误与回退后槽与事务全部释放，后续正常请求稳定 200
        follow = client.get(f"{ROOT}/analysis", query_string={"section": "overview"})
        assert follow.status_code == 200 and follow.get_json()["ok"] is True


@pytest.mark.parametrize(
    "due, state, risk, issue",
    [
        ("2026-10-13", "specified", "on_time", None),
        ("9999-12-31", "unspecified", "not_applicable", None),
        (None, "invalid", "unknown", "due_date_missing"),
    ],
)
def test_delivery_kernel_due_matrix_and_saved_comparison_contract(
    due: Optional[str], state: str, risk: str, issue: Optional[str]
) -> None:
    def _make(d: Any, finish: str = "2026-10-13T12:00:00", missing: bool = False) -> DeliveryBatch:
        head = {
            "batch_id": "B1",
            "part_no": "P1",
            "part_name": "零件",
            "quantity": 3,
            "priority": "urgent",
            "due_date": d,
        }
        ops = frozenset({"op-1", "op-2"} if missing else {"op-1"})
        tasks = (DeliveryTask("op-1", datetime_to_us(datetime.fromisoformat(finish))),)
        return DeliveryBatch(head, parse_stored_due_date(d), "batch-ref-1", ops, tasks, False, ())

    req = DeliveryRequest()
    idx = req.batch(_make(due), deferred_operation_refs=frozenset())
    row = req.project().rows([idx])[0]
    assert row["due_state"] == state and row["risk"] == risk and row["due_issue"] == issue
    assert row["schedule_complete"] is True and row["completion_state"] == "complete"
    if issue is not None:
        assert issue in row["issues"]
        diag = build_non_kernel_diagnosis(row, basis="report_live")
        assert diag is not None
        assert diag["kind"] == "invalid_due"
        assert diag["summary"] == "未填写交期，无法判断是否超期。"
        assert diag["confirmed_items"][0]["code"] == diag["data_gaps"][0]["code"] == "due_date_missing"
        assert diag["confirmed_items"][0]["label"] == "未填写交期"
        assert diag["confirmed_items"][0]["detail"] == "未填写交期，无法核算交期截止时刻。"
        assert diag["data_gaps"][0]["message"] == "未填写交期，无法判断是否超期。"
        assert diag["suggestion"] == "建议先到批次管理补填交期。"

    # 覆盖行对比与保存后重放对比完全一致，且拖期微秒与小时换算一致
    before_item = _make("2026-10-13", finish="2026-10-13T12:00:00")
    after_item = _make("2026-10-13", finish="2026-10-14T06:00:00")
    cmp_req = DeliveryRequest()
    b_i = cmp_req.batch(before_item, deferred_operation_refs=frozenset())
    a_i = cmp_req.batch(after_item, deferred_operation_refs=frozenset())
    pair = cmp_req.pair(b_i, a_i)
    projected = cmp_req.project()
    live_impact = projected.impact(a_i, pair)

    replay = DeliveryRequest()
    sb = replay.saved(projected.row(b_i))
    sa = replay.saved(projected.row(a_i))
    sp = replay.pair(sb, sa)
    assert replay.project().impact(sa, sp) == live_impact

    summary = delivery_summary([projected.row(a_i)])
    assert summary["total_tardiness_us"] is not None
    assert us_to_hours(summary["total_tardiness_us"]) == summary["total_tardiness_hours"]
    assert empty_delivery_summary()["batch_count"] == 0


def test_dashboard_external_due_and_gap_pagination_preserves_closed_and_unbounded_batches(
    env: Tuple[Any, Path],
) -> None:
    """W5B：值班台 25 道到期未发 + 25 道已完工未登记外协（含结案批）独立分页、保留历史已关闭与退出范围处置，
    且 20001 批次/20001 处置项不撞 413 悬崖。"""
    client, db_path = env
    install_wall_clock(client.application, lambda: datetime(2026, 9, 12, 12, 0, 0))
    with closing(open_test_connection(str(db_path))) as conn:
        conn.execute("BEGIN")
        conn.execute(
            "INSERT INTO OpTypes(op_type_id, name, category, remark, created_at) "
            "VALUES ('DT-EXT', '热处理', 'external', '', ?)",
            (STAMP,),
        )
        conn.execute(
            "INSERT INTO Suppliers(supplier_id, name, default_ext_us, status, remark, created_at) "
            "VALUES ('DS1', '外协厂1', 86400000000, 'active', '', ?)",
            (STAMP,),
        )
        # 25 道已完工未登记（先发 V2 含结案批 B-CLSD、报完工后再发 V3 退场）+ 25 道当前正式计划到期未发
        conn.execute(
            "INSERT INTO Batches(batch_id, part_no, part_name, quantity, due_date, priority, ready_status, "
            "remark, pinned, created_at, updated_at) VALUES "
            "('B-CLSD', 'DP1', '齿轮', 1, '2026-09-20', 'normal', 'yes', '', 0, ?, ?), "
            "('B-DUE', 'DP1', '齿轮', 1, '2026-09-20', 'normal', 'yes', '', 0, ?, ?)",
            (STAMP, STAMP, STAMP, STAMP),
        )
        v2_rows = [
            {
                "op_id": 31,
                "machine_id": "DM1",
                "operator_id": "DO1",
                "start_time": "2026-09-09T08:00:00",
                "end_time": "2026-09-09T10:00:00",
            }
        ]
        done_refs: List[str] = []
        for i in range(25):
            op_id_done = 500 + i
            conn.execute(
                "INSERT INTO BatchOperations(id, op_code, batch_id, seq, op_type_id, op_type_name, "
                "source, supplier_id, ext_us, created_at) VALUES (?, ?, 'B-CLSD', ?, 'DT-EXT', '热处理', 'external', 'DS1', 86400000000, ?)",
                (op_id_done, f"EXT-DONE-{i:02d}", i + 1, STAMP),
            )
            op_ref_done = conn.execute(
                "SELECT ref FROM WorkbenchPlanSourceRefs WHERE active=1 AND source_key=?",
                (str(op_id_done),),
            ).fetchone()[0]
            done_refs.append(op_ref_done)
            v2_rows.append(
                {
                    "op_id": op_id_done,
                    "supplier_id": "DS1",
                    "start_time": "2026-09-10T08:00:00",
                    "end_time": "2026-09-10T10:00:00",
                }
            )
        publish_official_plan(conn, 2, v2_rows, adopted_at="2026-09-09T12:00:00")
        for op_ref_done in done_refs:
            conn.execute(
                "INSERT INTO OperationExecutionStates("
                "operation_ref, active_report_count, known_completed_quantity, unknown_quantity_count, "
                "internal_complete_flag, external_complete_flag, any_actual_end, first_actual_start, max_actual_end, "
                "known_effective_hours_text, unknown_hour_count"
                ") VALUES (?, 1, 1, 0, 1, 1, 1, '2026-09-10T08:00:00', '2026-09-10T10:00:00', '1', 0)",
                (op_ref_done,),
            )
        due_rows = [
            {
                "op_id": 31,
                "machine_id": "DM1",
                "operator_id": "DO1",
                "start_time": "2026-09-09T08:00:00",
                "end_time": "2026-09-09T10:00:00",
            }
        ]
        due_refs: List[str] = []
        for i in range(25):
            op_id_due = 600 + i
            conn.execute(
                "INSERT INTO BatchOperations(id, op_code, batch_id, seq, op_type_id, op_type_name, "
                "source, supplier_id, ext_us, created_at) VALUES (?, ?, 'B-DUE', ?, 'DT-EXT', '热处理', 'external', 'DS1', 86400000000, ?)",
                (op_id_due, f"EXT-DUE-{i:02d}", i + 1, STAMP),
            )
            due_refs.append(
                conn.execute(
                    "SELECT ref FROM WorkbenchPlanSourceRefs WHERE active=1 AND source_key=?",
                    (str(op_id_due),),
                ).fetchone()[0]
            )
            due_rows.append(
                {
                    "op_id": op_id_due,
                    "supplier_id": "DS1",
                    "start_time": "2026-09-11T08:00:00",
                    "end_time": "2026-09-12T08:00:00",
                }
            )
        publish_official_plan(conn, 3, due_rows, adopted_at="2026-09-11T12:00:00")
        assert len(done_refs) == 25
        assert WorkbenchExecutionRepository(conn).closed_out_operation_refs(done_refs, 3) == frozenset(done_refs)
        conn.commit()

    ext_resp = client.get(ROOT, query_string={"category": "external", "size": 10})
    assert ext_resp.status_code == 200, ext_resp.get_json()
    ext_body = ext_resp.get_json()
    assert set(ext_body["meta"]) == {"as_of"}
    ext_cat = ext_body["data"]["categories"]["external"]
    assert ext_cat["unregistered_due_count"] == 25
    assert len(ext_cat["unregistered_due_items"]) == 20
    assert ext_cat["unregistered_due_page"] == {
        "number": 1,
        "size": 20,
        "total": 25,
        "pages": 2,
    }
    assert ext_cat["completed_unregistered_count"] == 25
    assert ext_cat["unknown_count"] == 25 and ext_cat["risk_count"] is None
    assert len(ext_cat["evaluation_gaps"]) == 20
    completed_group = next(
        group for group in ext_cat["evaluation_gap_groups"] if group["kind"] == "completed_unregistered"
    )
    assert completed_group["count"] == 25
    assert completed_group["page"] == {
        "number": 1,
        "size": 20,
        "total": 25,
        "pages": 2,
    }

    # 无状态子分页翻第 2 页核全 25 条并集，覆盖改页长与越界 400
    due_p2_resp = client.get(f"{ROOT}/external/unregistered-due", query_string={"page": 2, "size": 20})
    assert due_p2_resp.status_code == 200, due_p2_resp.get_json()
    due_p2 = due_p2_resp.get_json()
    assert len(due_p2["data"]["items"]) == 5
    assert {r["operation_ref"] for r in ext_cat["unregistered_due_items"] + due_p2["data"]["items"]} == set(due_refs)

    due_resized = client.get(f"{ROOT}/external/unregistered-due", query_string={"page": 1, "size": 50})
    assert due_resized.status_code == 200, due_resized.get_json()
    due_resized_body = due_resized.get_json()
    assert due_resized_body["data"]["page"] == {"number": 1, "size": 50, "total": 25, "pages": 1}
    assert {r["operation_ref"] for r in due_resized_body["data"]["items"]} == set(due_refs)

    due_oob = client.get(f"{ROOT}/external/unregistered-due", query_string={"page": 3, "size": 20})
    assert due_oob.status_code == 400 and due_oob.get_json()["error"]["code"] == "invalid_input"

    gap_p2_resp = client.get(
        f"{ROOT}/gaps",
        query_string={
            "category": "external",
            "kind": "completed_unregistered",
            "page": 2,
            "size": 20,
        },
    )
    assert gap_p2_resp.status_code == 200, gap_p2_resp.get_json()
    gap_p2 = gap_p2_resp.get_json()
    assert len(gap_p2["data"]["items"]) == 5
    embedded_completed = [g for g in ext_cat["evaluation_gaps"] if g["kind"] == "completed_unregistered"]
    assert {r["operation_ref"] for r in embedded_completed + gap_p2["data"]["items"]} == set(done_refs)

    gap_resized = client.get(
        f"{ROOT}/gaps",
        query_string={
            "category": "external",
            "kind": "completed_unregistered",
            "page": 1,
            "size": 50,
        },
    )
    assert gap_resized.status_code == 200, gap_resized.get_json()
    gap_resized_body = gap_resized.get_json()
    assert gap_resized_body["data"]["page"] == {"number": 1, "size": 50, "total": 25, "pages": 1}
    assert {r["operation_ref"] for r in gap_resized_body["data"]["items"]} == set(done_refs)

    gap_oob = client.get(
        f"{ROOT}/gaps",
        query_string={
            "category": "external",
            "kind": "completed_unregistered",
            "page": 3,
            "size": 20,
        },
    )
    assert gap_oob.status_code == 400 and gap_oob.get_json()["error"]["code"] == "invalid_input"

    # 扩容至 20001 批次 + 20001 处置状态（含已关闭历史处置），子分页、整页主列表与待排分析分页均稳定 200
    with closing(open_test_connection(str(db_path))) as conn:
        conn.execute("BEGIN")
        conn.executemany(
            "INSERT INTO Batches(batch_id, part_no, part_name, quantity, due_date, priority, ready_status, "
            "remark, pinned, created_at, updated_at) VALUES (?, 'DP1', '齿轮', 1, '2026-10-01', 'normal', 'yes', '', 0, ?, ?)",
            [(f"SCALE-{i:05d}", STAMP, STAMP) for i in range(20001)],
        )
        scale_items = conn.execute(
            "SELECT ref, entity_key FROM WorkbenchEntityRefs "
            "WHERE kind = 'batch' AND active = 1 AND entity_key LIKE 'SCALE-%' "
            "ORDER BY entity_key"
        ).fetchall()
        assert len(scale_items) == 20001
        conn.executemany(
            "INSERT INTO WorkbenchDashboardStates("
            "item_ref, category, batch_ref, task_ref, outsourcing_ref, revision, handling_json, origin_json, updated_at"
            ") VALUES (?, 'delivery', ?, NULL, NULL, 1, ?, ?, ?)",
            [
                (
                    f"delivery-{batch_ref}",
                    batch_ref,
                    '{"status":"closed","owner":"调度员","deadline":null,"action":"已结","remark":null,'
                    '"completed_at":"2026-09-10T10:00:00","completion_evidence":"完成",'
                    '"evidence_reference_text":null,"evidence_ref":null}',
                    '{"item_ref":"delivery-'
                    + batch_ref
                    + '","category":"delivery","subject":"'
                    + batch_id
                    + ' · 齿轮","source":{"kind":"planned_delivery"},"risk":{"active":null},"navigation":[]}',
                    "2026-09-10T10:00:00",
                )
                for batch_ref, batch_id in scale_items
            ],
        )
        conn.commit()

    big = client.get(ROOT, query_string={"category": "delivery", "status": "closed", "page": 1, "size": 10})
    assert big.status_code == 200, big.get_json()
    big_data = big.get_json()["data"]
    assert big_data["page"]["total"] == 20001 and len(big_data["items"]) == 10
    assert big_data["items"][0]["source_state"] == "not_currently_evaluated"
    assert big_data["categories"]["material"]["assessed_count"] >= 20001
    mat_page1 = client.get(f"{ROOT}/analysis", query_string={"section": "material", "page": 1, "size": 10})
    assert mat_page1.status_code == 200
    mat_page2 = client.get(f"{ROOT}/analysis", query_string={"section": "material", "page": 2, "size": 10})
    assert mat_page2.status_code == 200 and len(mat_page2.get_json()["data"]["pending"]["items"]) == 10


def test_dashboard_l1_l2_same_day_single_slot_per_second_red_and_midnight_rollover(
    env: Tuple[Any, Path], monkeypatch: pytest.MonkeyPatch
) -> None:
    """L1/L2 核心不变量：
    1) 同日跨秒仅占 1 个 L1 board_raw 槽且不二次查库，analysis["as_of"] 精确回填本次请求时钟；
    2) start_us / end_us 跨秒即在 L2 翻红（DB1 跨 end_us 触发 unclosed_past_planned_end，
       DB-NODUE 跨 start_us 触发未报工 feedback_pending 并带有效 source_digest 可成功提交 transition）；
    3) 跨午夜 material_day 换键触发 L1 重算并反映次日到料齐套。"""
    from tests.workbench.wb_catalog_support import LedgerCase

    client, db_path = env
    # 预先给 DB1 录一条在制未完工报工（1/4 件），将物料需求 id=51 置为已复核并录入跨日到料（09-09 到 2 + 09-10 到 8 = 10 齐套）
    with closing(open_test_connection(str(db_path))) as conn:
        case = LedgerCase(conn)
        case.command(
            "create",
            case.task(1, 31),
            {
                "actual_start": "2026-09-09T08:05:00",
                "actual_end": "2026-09-09T08:35:00",
                "completed_quantity": 1,
                "effective_processing_hours": 0.5,
                "actual_machine_ref": case.ref("machine", "DM1"),
                "actual_operator_ref": case.ref("operator", "DO1"),
                "declared_operator": "李工",
                "remark": "",
            },
        )
        conn.execute(
            "UPDATE BatchMaterials SET available_micro = 0, available_rem = 0, available_den = 1, reviewed_batch_quantity = 4 WHERE id = 51"
        )
        conn.execute(
            "INSERT INTO BatchMaterialArrivals(id, requirement_id, arrival_date, qty_micro) "
            "VALUES (80, 51, '2026-09-09', 2000000), (81, 51, '2026-09-10', 8000000)"
        )
        conn.commit()

    clock = [datetime(2026, 9, 9, 9, 59, 59)]
    install_wall_clock(client.application, lambda: clock[0])
    cache = get_read_cache(client.application)
    cache.clear()

    l1_captures = [0]
    orig_capture = dashboard_route.capture_dashboard_board_raw
    orig_capture_fallback = dashboard_route.capture_dashboard_board_raw_from_facts

    def spy_capture(*args, **kwargs):
        l1_captures[0] += 1
        return orig_capture(*args, **kwargs)

    def spy_capture_fallback(*args, **kwargs):
        l1_captures[0] += 1
        return orig_capture_fallback(*args, **kwargs)

    monkeypatch.setattr(dashboard_route, "capture_dashboard_board_raw", spy_capture)
    monkeypatch.setattr(dashboard_route, "capture_dashboard_board_raw_from_facts", spy_capture_fallback)

    def board_raw_slots() -> List[Tuple[Any, ...]]:
        return [key for key in cache._snapshots if isinstance(key, tuple) and key and key[0] == "dashboard_board_raw"]

    # T1 = 09:59:59：DB1 距计划完工 10:00 尚差 1s，DB-NODUE 距计划开工 10:00 尚差 1s -> 两者均不翻红；DB1 今日仍缺料
    t1_resp = client.get(ROOT, query_string={"category": "all", "size": 50})
    assert t1_resp.status_code == 200, t1_resp.get_json()
    t1_body = t1_resp.get_json()
    assert t1_body["meta"]["as_of"] == "2026-09-09T09:59:59"
    assert t1_body["data"]["analysis"]["as_of"] == "2026-09-09T09:59:59"
    assert l1_captures[0] == 1
    assert len(board_raw_slots()) == 1 and board_raw_slots()[0][2] == "2026-09-09"
    assert [row for row in t1_body["data"]["items"] if row["category"] == "actual"] == []
    assert t1_body["data"]["categories"]["material"]["known_risk_count"] == 1

    # T2 = 10:00:01（同日跨秒）：仅占同一 L1 槽、0 次二次 L1 查库；DB1 跨 end_us 与 DB-NODUE 跨 start_us 同时翻红
    clock[0] = datetime(2026, 9, 9, 10, 0, 1)
    t2_resp = client.get(ROOT, query_string={"category": "actual", "size": 50})
    assert t2_resp.status_code == 200, t2_resp.get_json()
    t2_body = t2_resp.get_json()
    assert t2_body["meta"]["as_of"] == "2026-09-09T10:00:01"
    assert t2_body["data"]["analysis"]["as_of"] == "2026-09-09T10:00:01"
    assert l1_captures[0] == 1
    assert len(board_raw_slots()) == 1
    actual_by_batch = {row["source"]["batch_id"]: row for row in t2_body["data"]["items"]}
    assert set(actual_by_batch) == {"DB1", "DB-NODUE"}
    assert "unclosed_past_planned_end" in actual_by_batch["DB1"]["source"]["risk_codes"]
    nodue_item = actual_by_batch["DB-NODUE"]
    assert nodue_item["source"]["risk_codes"] == ["feedback_pending"]
    assert nodue_item["capabilities"].get("transition") and nodue_item["source_digest"]

    # 同时复核 /dashboard/analysis 在 T2 回填准确 as_of
    ana_t2 = client.get(f"{ROOT}/analysis", query_string={"section": "overview"})
    assert ana_t2.status_code == 200
    assert ana_t2.get_json()["data"]["as_of"] == "2026-09-09T10:00:01"

    # T3 = 次日 00:00:01（跨午夜且零数据库写入）：仅 material_day 换键即触发 L1 重算，次日到料使 DB1 齐套风险归零
    clock[0] = datetime(2026, 9, 10, 0, 0, 1)
    t3_resp = client.get(ROOT, query_string={"category": "material", "size": 50})
    assert t3_resp.status_code == 200, t3_resp.get_json()
    t3_body = t3_resp.get_json()
    assert t3_body["meta"]["as_of"] == "2026-09-10T00:00:01"
    assert t3_body["data"]["analysis"]["as_of"] == "2026-09-10T00:00:01"
    assert l1_captures[0] == 2
    assert {key[2] for key in board_raw_slots()} == {"2026-09-09", "2026-09-10"}
    assert t3_body["data"]["categories"]["material"]["known_risk_count"] == 0

    # 未报工 feedback_pending 条目用 L2 产出的基线提交 transition 成功落库
    submitted = _transition(
        client,
        nodue_item["item_ref"],
        _expected_basis(nodue_item),
        "wb-l1-l2-feedback-pending-0001",
        "following",
        "催促开工报工",
        None,
    )
    assert submitted.status_code == 200 and submitted.get_json()["result"] == "committed"


def test_dashboard_list_clamps_overflow_page_after_shrink_and_keeps_subreads_strict(
    env: Tuple[Any, Path],
) -> None:
    """A05：值班台主板超页按实页夹取并附带完整 capabilities/source_digest，缩页与空集恢复第 1 页；
    非法页码与历史/分析/缺口/外协子读仍严格 400。"""
    client, db_path = env
    install_wall_clock(client.application, lambda: ANALYSIS_CLOCK)

    # 初始 5 条风险（delivery/material/2*downtime/actual），按 size=2 共 3 页（末页 1 条）；含未报工 actual 项
    p3_resp = client.get(ROOT, query_string={"page": 3, "size": 2, "sort": "category", "direction": "asc"})
    assert p3_resp.status_code == 200, p3_resp.get_json()
    p3_data = p3_resp.get_json()["data"]
    assert p3_data["page"]["total"] == 5 and p3_data["page"]["pages"] == 3 and p3_data["page"]["number"] == 3
    assert len(p3_data["items"]) == 1
    assert p3_data["items"][0]["capabilities"] and p3_data["items"][0]["source_digest"]

    # 超页请求（page=5）夹取到实页 3，返回与第 3 页完全一致的条目与有效写基线
    clamped_resp = client.get(
        ROOT,
        query_string={
            "page": 5,
            "size": 2,
            "sort": "category",
            "direction": "asc",
            "check_item_ref": p3_data["items"][0]["item_ref"],
        },
    )
    assert clamped_resp.status_code == 200, clamped_resp.get_json()
    clamped = clamped_resp.get_json()["data"]
    assert clamped["page"]["number"] == 3 and clamped["page"]["pages"] == 3 and clamped["page"]["total"] == 5
    assert [row["item_ref"] for row in clamped["items"]] == [row["item_ref"] for row in p3_data["items"]]
    assert clamped["checked_item"] == {"item_ref": p3_data["items"][0]["item_ref"], "in_scope": True}
    assert all(row["capabilities"] and row["source_digest"] for row in clamped["items"])

    # 模拟数据缩页 ①：取消停机后总条数从 5 缩到 3（delivery/material/actual，共 2 页），旧末页 page=3 夹取回实页 2
    with closing(open_test_connection(str(db_path))) as conn:
        conn.execute("UPDATE MachineDowntimes SET status = 'cancelled' WHERE id = 61")
        conn.commit()
    shrunk_p2_resp = client.get(ROOT, query_string={"page": 3, "size": 2, "sort": "category", "direction": "asc"})
    assert shrunk_p2_resp.status_code == 200, shrunk_p2_resp.get_json()
    shrunk_p2 = shrunk_p2_resp.get_json()["data"]
    assert shrunk_p2["page"]["number"] == 2 and shrunk_p2["page"]["pages"] == 2 and shrunk_p2["page"]["total"] == 3
    assert [row["category"] for row in shrunk_p2["items"]] == ["material"]
    assert shrunk_p2["items"][0]["capabilities"] and shrunk_p2["items"][0]["source_digest"]

    # 模拟数据缩页 ②：补齐 DB1 齐套并复核后总条数从 3 缩到 2（只剩 delivery + 未报工 actual，共 1 页），
    # 旧末页 page=2 夹取回实页 1，且未报工 actual 项仍正确返回 capabilities/source_digest。
    with closing(open_test_connection(str(db_path))) as conn:
        conn.execute("UPDATE Batches SET ready_status = 'yes' WHERE batch_id = 'DB1'")
        conn.execute(
            "UPDATE BatchMaterials SET available_micro = 10000000, available_rem = 0, available_den = 1, ready_status = 'yes', reviewed_batch_quantity = 4 WHERE id = 51"
        )
        conn.commit()
    shrunk_resp = client.get(ROOT, query_string={"page": 2, "size": 2, "sort": "category", "direction": "asc"})
    assert shrunk_resp.status_code == 200, shrunk_resp.get_json()
    shrunk = shrunk_resp.get_json()["data"]
    assert shrunk["page"]["number"] == 1 and shrunk["page"]["pages"] == 1 and shrunk["page"]["total"] == 2
    assert [row["category"] for row in shrunk["items"]] == ["actual", "delivery"]
    actual_item = shrunk["items"][0]
    assert actual_item["source"]["risk_codes"] == ["feedback_pending"]
    assert actual_item["capabilities"] and actual_item["source_digest"]

    # 空筛选结果超页（page=3）夹取到第 1 页、0 行
    empty_resp = client.get(ROOT, query_string={"page": 3, "size": 2, "query": "不存在的筛选词"})
    assert empty_resp.status_code == 200, empty_resp.get_json()
    empty_data = empty_resp.get_json()["data"]
    assert empty_data["page"]["number"] == 1 and empty_data["page"]["pages"] == 1 and empty_data["page"]["total"] == 0
    assert empty_data["items"] == []

    # 非法页码（page=0）与历史/分析/缺口/外协子读仍严格 400
    assert client.get(ROOT, query_string={"page": 0, "size": 2}).status_code == 400
    assert client.get(f"{ROOT}/external/unregistered-due", query_string={"page": 2, "size": 20}).status_code == 400
    assert client.get(f"{ROOT}/gaps", query_string={"category": "delivery", "page": 2, "size": 20}).status_code == 400
    assert (
        client.get(f"{ROOT}/analysis", query_string={"section": "delivery", "page": 9, "size": 20}).status_code == 400
    )
    assert (
        client.get(
            f"{ROOT}/items/{actual_item['item_ref']}/history",
            query_string={"history_page": 2, "size": 20},
        ).status_code
        == 400
    )


def test_dashboard_exact_fraction_readiness_and_fraction_dto(env: Tuple[Any, Path]) -> None:
    """B5：1/6 + 1/6 == 1/3 精确分数看板齐套（主板、单条详情、待排分析三口统一输出 *_fraction，
    待复核 available is None 时同步返回 None，写守卫 source_revision 精确区分 (333333,1,3) 与 (333333,0,1)）。"""
    client, db_path = env
    clock = [datetime(2026, 9, 9, 9, 30, 0)]
    install_wall_clock(client.application, lambda: clock[0])

    with closing(open_test_connection(str(db_path))) as conn:
        conn.execute("BEGIN")
        conn.execute(
            "INSERT INTO Batches(batch_id, part_no, part_name, quantity, due_date, priority, ready_status, "
            "remark, pinned, created_at, updated_at) VALUES "
            "('DB-FRAC', 'DP1', '分数齐套批', 3, '2026-09-25', 'normal', 'no', '', 0, ?, ?), "
            "('DB-FRAC-REV', 'DP1', '待复核分数批', 3, '2026-09-25', 'normal', 'no', '', 0, ?, ?)",
            (STAMP, STAMP, STAMP, STAMP),
        )
        # 需求 = 1/3 = (333333, 1, 3)；到料分两笔各 1/6 = (166666, 2, 3)（09-09 与 09-10）
        conn.execute(
            "INSERT INTO BatchMaterials("
            "id, batch_id, material_id, required_micro, required_rem, required_den, "
            "available_micro, available_rem, available_den, ready_status, reviewed_batch_quantity, quantity_review_required"
            ") VALUES "
            "(58, 'DB-FRAC', 'DMAT', 333333, 1, 3, 0, 0, 1, 'no', 3, 0), "
            "(59, 'DB-FRAC-REV', 'DMAT', 333333, 1, 3, 0, 0, 1, 'no', NULL, 1)"
        )
        conn.execute(
            "INSERT INTO BatchMaterialArrivals(id, requirement_id, arrival_date, qty_micro, qty_rem, qty_den) VALUES "
            "(90, 58, '2026-09-09', 166666, 2, 3), "
            "(91, 58, '2026-09-10', 166666, 2, 3)"
        )
        rev_batch_ref = conn.execute(
            "SELECT ref FROM WorkbenchEntityRefs WHERE kind = 'batch' AND entity_key = 'DB-FRAC-REV' AND active = 1"
        ).fetchone()[0]
        conn.commit()

    # T1 = 2026-09-09：仅到 1/6 < 1/3 -> partial，主板/详情/待排分析一致输出 *_fraction；
    # 未建处置的待复核批 DB-FRAC-REV 按「未知不告警」契约归入主板 unknown_count 与 evaluation_gaps，
    # 并在待排分析 material 分区输出 required=1/3、available 与 available_quantity_fraction 均为 None。
    board_t1 = client.get(ROOT, query_string={"category": "material", "size": 50})
    assert board_t1.status_code == 200, board_t1.get_json()
    board_t1_data = board_t1.get_json()["data"]
    mat_cat_t1 = board_t1_data["categories"]["material"]
    assert mat_cat_t1["unknown_count"] == 1
    assert mat_cat_t1["risk_count"] is None
    assert mat_cat_t1["known_risk_count"] == 2
    assert any(
        gap["source_ref"] == rev_batch_ref and gap["code"] == "readiness_unknown"
        for gap in mat_cat_t1["evaluation_gaps"]
    )
    by_batch_t1 = {row["source"]["batch_id"]: row for row in board_t1_data["items"]}
    assert "DB-FRAC-REV" not in by_batch_t1
    frac_item_t1 = by_batch_t1["DB-FRAC"]
    assert frac_item_t1["source"]["ready_status"] == "partial"
    assert frac_item_t1["risk"]["code"] == "not_ready"
    req_t1 = frac_item_t1["source"]["requirements"][0]
    assert req_t1["required_quantity"] == 0.333333
    assert req_t1["required_quantity_fraction"] == "1/3"
    assert req_t1["available_quantity"] == 0.166667
    assert req_t1["available_quantity_fraction"] == "1/6"
    assert req_t1["ready_status"] == "no"

    # 单条详情直读（走 load_material_item -> _extract_material_chunk）与主板一致
    detail_t1 = client.get(f"{ROOT}/items/{frac_item_t1['item_ref']}")
    assert detail_t1.status_code == 200, detail_t1.get_json()
    assert detail_t1.get_json()["data"]["item"]["source"]["requirements"] == [req_t1]

    # 待排分析 material 分区（走 _load_material_page -> project_batch_material_view）
    ana_t1 = client.get(f"{ROOT}/analysis", query_string={"section": "material", "page": 1, "size": 50})
    assert ana_t1.status_code == 200, ana_t1.get_json()
    ana_by_batch_t1 = {row["batch_id"]: row for row in ana_t1.get_json()["data"]["pending"]["items"]}
    assert ana_by_batch_t1["DB-FRAC"]["ready_status"] == "partial"
    assert ana_by_batch_t1["DB-FRAC"]["requirements"] == [req_t1]
    ana_rev_t1 = ana_by_batch_t1["DB-FRAC-REV"]
    assert ana_rev_t1["ready_status"] is None
    unrev_req_t1 = ana_rev_t1["requirements"][0]
    assert unrev_req_t1["required_quantity"] == 0.333333
    assert unrev_req_t1["required_quantity_fraction"] == "1/3"
    assert unrev_req_t1["available_quantity"] is None
    assert unrev_req_t1["available_quantity_fraction"] is None
    assert unrev_req_t1["ready_status"] is None

    # T2 = 2026-09-10（未建处置）：两笔 1/6 + 1/6 == 1/3 精确齐套，主板退风险、未建处置详情 404，
    # 待排分析齐套且 available_quantity_fraction == "1/3"
    clock[0] = datetime(2026, 9, 10, 9, 30, 0)
    board_t2 = client.get(ROOT, query_string={"category": "material", "size": 50})
    assert board_t2.status_code == 200, board_t2.get_json()
    board_t2_data = board_t2.get_json()["data"]
    assert board_t2_data["categories"]["material"]["known_risk_count"] == 1
    assert "DB-FRAC" not in {row["source"]["batch_id"] for row in board_t2_data["items"]}

    detail_t2_unhandled = client.get(f"{ROOT}/items/{frac_item_t1['item_ref']}")
    assert detail_t2_unhandled.status_code == 404
    assert detail_t2_unhandled.get_json()["error"]["code"] == "entity_not_found"

    ana_t2 = client.get(f"{ROOT}/analysis", query_string={"section": "material", "page": 1, "size": 50})
    assert ana_t2.status_code == 200, ana_t2.get_json()
    ana_frac_t2 = next(row for row in ana_t2.get_json()["data"]["pending"]["items"] if row["batch_id"] == "DB-FRAC")
    assert ana_frac_t2["ready_status"] == "yes"
    req_t2 = ana_frac_t2["requirements"][0]
    assert req_t2["required_quantity"] == 0.333333
    assert req_t2["required_quantity_fraction"] == "1/3"
    assert req_t2["available_quantity"] == 0.333333
    assert req_t2["available_quantity_fraction"] == "1/3"
    assert req_t2["ready_status"] == "yes"

    # 写守卫 source_digest 精确区分 (333333, 1, 3) 与实称 (333333, 0, 1)：仅改 rem/den 必拒旧基线 (409)
    clock[0] = datetime(2026, 9, 9, 9, 30, 0)
    basis_before = _expected_basis(frac_item_t1)
    with closing(open_test_connection(str(db_path))) as conn:
        conn.execute("UPDATE BatchMaterials SET required_rem = 0, required_den = 1 WHERE id = 58")
        conn.commit()
    stale_resp = _transition(
        client,
        frac_item_t1["item_ref"],
        basis_before,
        "wb-b5-frac-guard-0001",
        "following",
        "核对分数变更",
        None,
    )
    assert stale_resp.status_code == 409 and stale_resp.get_json()["error"]["code"] == "stale_write"

    # 已建处置后复核主板与详情两条 projection.py 链路：
    # 1) 切 T2 精确齐套保留条目并输出 risk.active=False / code=ready / available_quantity_fraction="1/3"；
    # 2) 进入改量待复核态保留条目并输出 readiness_unknown / available(_fraction) == None。
    with closing(open_test_connection(str(db_path))) as conn:
        conn.execute("UPDATE BatchMaterials SET required_rem = 1, required_den = 3 WHERE id = 58")
        conn.commit()
    refreshed_frac = next(
        row
        for row in client.get(ROOT, query_string={"category": "material", "size": 50}).get_json()["data"]["items"]
        if row["item_ref"] == frac_item_t1["item_ref"]
    )
    saved_resp = _transition(
        client,
        frac_item_t1["item_ref"],
        _expected_basis(refreshed_frac),
        "wb-b5-frac-review-0001",
        "following",
        "跟进缺料",
        None,
    )
    assert saved_resp.status_code == 200 and saved_resp.get_json()["result"] == "committed"

    clock[0] = datetime(2026, 9, 10, 9, 30, 0)
    board_t2_saved = client.get(ROOT, query_string={"category": "material", "size": 50})
    assert board_t2_saved.status_code == 200, board_t2_saved.get_json()
    saved_t2_board_item = next(
        row for row in board_t2_saved.get_json()["data"]["items"] if row["item_ref"] == frac_item_t1["item_ref"]
    )
    assert saved_t2_board_item["source"]["ready_status"] == "yes"
    assert saved_t2_board_item["risk"]["active"] is False and saved_t2_board_item["risk"]["code"] == "ready"
    assert saved_t2_board_item["source"]["requirements"] == [req_t2]

    detail_t2 = client.get(f"{ROOT}/items/{frac_item_t1['item_ref']}")
    assert detail_t2.status_code == 200, detail_t2.get_json()
    detail_t2_item = detail_t2.get_json()["data"]["item"]
    assert detail_t2_item["source"]["ready_status"] == "yes"
    assert detail_t2_item["risk"]["active"] is False and detail_t2_item["risk"]["code"] == "ready"
    assert detail_t2_item["source"]["requirements"] == [req_t2]

    with closing(open_test_connection(str(db_path))) as conn:
        conn.execute(
            "UPDATE BatchMaterials SET reviewed_batch_quantity = NULL, quantity_review_required = 1 WHERE id = 58"
        )
        conn.commit()

    board_rev = client.get(ROOT, query_string={"category": "material", "size": 50})
    assert board_rev.status_code == 200, board_rev.get_json()
    board_rev_data = board_rev.get_json()["data"]
    assert board_rev_data["categories"]["material"]["unknown_count"] == 2
    rev_board_item = next(row for row in board_rev_data["items"] if row["item_ref"] == frac_item_t1["item_ref"])
    assert rev_board_item["risk"]["active"] is None and rev_board_item["risk"]["code"] == "readiness_unknown"
    assert rev_board_item["source"]["ready_status"] is None
    assert rev_board_item["source"]["requirements"] == [unrev_req_t1]

    detail_rev = client.get(f"{ROOT}/items/{frac_item_t1['item_ref']}")
    assert detail_rev.status_code == 200, detail_rev.get_json()
    rev_detail_item = detail_rev.get_json()["data"]["item"]
    assert rev_detail_item["risk"]["active"] is None and rev_detail_item["risk"]["code"] == "readiness_unknown"
    assert rev_detail_item["source"]["ready_status"] is None
    assert rev_detail_item["source"]["requirements"] == [unrev_req_t1]


def test_dashboard_future_arrival_fraction_change_invalidates_source_digest(env: Tuple[Any, Path]) -> None:
    """B5-R1-N02② & B6-R1-A03：
    1) 物料看板：仅修改批次备注、物料备注不使原 4 元组基线失效（仍返 200 committed）；仅修改明日到料
       （> day，不影响当日齐套与公开 source）的精确分数为实称时，内部 arrival_revision 变化使旧基线返 409 stale_write；
    2) 实绩看板：仅修改报工备注旋转 revision_ref 不使原 4 元组基线失效（仍返 200 committed）；修改多笔报工中
       单笔 actual_end 使 report_facts 变化，原基线必返 409 stale_write。"""
    from tests.workbench.wb_catalog_support import LedgerCase

    client, db_path = env
    clock = [ANALYSIS_CLOCK]
    install_wall_clock(client.application, lambda: clock[0])

    with closing(open_test_connection(str(db_path))) as conn:
        conn.execute("BEGIN")
        conn.execute(
            "UPDATE BatchMaterials SET reviewed_batch_quantity = 4, quantity_review_required = 0 WHERE id = 51"
        )
        conn.execute(
            "INSERT INTO BatchMaterialArrivals(id, requirement_id, arrival_date, qty_micro, qty_rem, qty_den) "
            "VALUES (95, 51, '2026-09-10', 333333, 1, 3)"
        )
        db1_ref = conn.execute(
            "SELECT ref FROM WorkbenchEntityRefs WHERE kind = 'batch' AND entity_key = 'DB1' AND active = 1"
        ).fetchone()[0]
        conn.commit()

    item_ref = f"material-{db1_ref}"
    detail_before_resp = client.get(f"{ROOT}/items/{item_ref}")
    assert detail_before_resp.status_code == 200, detail_before_resp.get_json()
    item_before = detail_before_resp.get_json()["data"]["item"]
    source_before = item_before["source"]
    basis_before = _expected_basis(item_before)
    assert source_before["ready_status"] == "partial"
    assert source_before["requirements"][0]["available_quantity"] == 2.0
    assert source_before["requirements"][0]["available_quantity_fraction"] is None

    # 仅修改批次备注与物料备注（推进粗粒度实体 revision，但物料事实未变）：原 4 元组基线提交仍返 200 committed
    with closing(open_test_connection(str(db_path))) as conn:
        conn.execute("UPDATE Batches SET remark = '仅改批次备注' WHERE batch_id = 'DB1'")
        conn.execute("UPDATE Materials SET remark = '仅改物料备注' WHERE material_id = 'DMAT'")
        conn.commit()

    remark_ok_resp = _transition(
        client,
        item_ref,
        basis_before,
        "wb-b6-mat-remark-ok-0001",
        "following",
        "批次与物料备注变更不漂移基线",
        None,
    )
    assert remark_ok_resp.status_code == 200 and remark_ok_resp.get_json()["result"] == "committed"

    detail_after_remark = client.get(f"{ROOT}/items/{item_ref}")
    assert detail_after_remark.status_code == 200, detail_after_remark.get_json()
    item_after_remark = detail_after_remark.get_json()["data"]["item"]
    basis_after_remark = _expected_basis(item_after_remark)
    assert basis_after_remark["expected_source_digest"] == basis_before["expected_source_digest"]

    # 仅将明日到料从 (333_333, 1, 3) 改为实称 (333_333, 0, 1)
    with closing(open_test_connection(str(db_path))) as conn:
        conn.execute("UPDATE BatchMaterialArrivals SET qty_rem = 0, qty_den = 1 WHERE id = 95")
        conn.commit()

    detail_after_resp = client.get(f"{ROOT}/items/{item_ref}")
    assert detail_after_resp.status_code == 200, detail_after_resp.get_json()
    item_after = detail_after_resp.get_json()["data"]["item"]
    source_after = item_after["source"]
    basis_after = _expected_basis(item_after)
    assert source_after == source_before
    assert basis_after["expected_source_digest"] != basis_after_remark["expected_source_digest"]

    stale_resp = _transition(
        client,
        item_ref,
        basis_after_remark,
        "wb-b5-future-arr-stale-0001",
        "following",
        "核对明日到料精确修订",
        None,
    )
    assert stale_resp.status_code == 409 and stale_resp.get_json()["error"]["code"] == "stale_write"

    ok_resp = _transition(
        client,
        item_ref,
        basis_after,
        "wb-b5-future-arr-fresh-0001",
        "following",
        "核对明日到料精确修订",
        None,
    )
    assert ok_resp.status_code == 200 and ok_resp.get_json()["result"] == "committed"

    # 实绩看板：为 DB1 录入 2 笔在制报工并推进时钟至计划完工后，触发 unclosed_past_planned_end
    with closing(open_test_connection(str(db_path))) as conn:
        case = LedgerCase(conn)
        dm1_ref, do1_ref = case.ref("machine", "DM1"), case.ref("operator", "DO1")
        r1 = case.command(
            "create",
            case.task(1, 31),
            {
                "actual_start": "2026-09-09T08:05:00",
                "actual_end": "2026-09-09T08:35:00",
                "completed_quantity": 1,
                "effective_processing_hours": 0.5,
                "actual_machine_ref": dm1_ref,
                "actual_operator_ref": do1_ref,
                "declared_operator": "李工",
                "remark": "首笔报工",
            },
        )["data"]["rows"][0]
        case.command(
            "create",
            case.task(1, 31),
            {
                "actual_start": "2026-09-09T08:40:00",
                "actual_end": "2026-09-09T09:10:00",
                "completed_quantity": 1,
                "effective_processing_hours": 0.5,
                "actual_machine_ref": dm1_ref,
                "actual_operator_ref": do1_ref,
                "declared_operator": "李工",
                "remark": "次笔报工",
            },
        )

    clock[0] = datetime(2026, 9, 9, 10, 5, 0)
    actual_list_resp = client.get(ROOT, query_string={"category": "actual", "size": 50})
    assert actual_list_resp.status_code == 200, actual_list_resp.get_json()
    actual_item = next(
        row for row in actual_list_resp.get_json()["data"]["items"] if row["source"]["batch_id"] == "DB1"
    )
    actual_ref = actual_item["item_ref"]
    actual_basis = _expected_basis(actual_item)

    # 仅修改第 1 笔报工备注（旋转 revision_ref，不改实绩事实）：原 4 元组基线提交仍返 200 committed
    with closing(open_test_connection(str(db_path))) as conn:
        case = LedgerCase(conn)
        case.command(
            "correct",
            r1["report_ref"],
            {
                "original_revision_ref": case.report_projection(r1["report_ref"]).revision_ref,
                "remark": "仅改报工备注",
                "reason": "补充现场备注",
                "declared_operator": "李工",
            },
        )

    actual_remark_ok = _transition(
        client,
        actual_ref,
        actual_basis,
        "wb-b6-actual-remark-ok-0001",
        "following",
        "报工备注变更不漂移基线",
        None,
    )
    assert actual_remark_ok.status_code == 200 and actual_remark_ok.get_json()["result"] == "committed"

    actual_after_remark = client.get(f"{ROOT}/items/{actual_ref}").get_json()["data"]["item"]
    actual_basis2 = _expected_basis(actual_after_remark)
    assert actual_basis2["expected_source_digest"] == actual_basis["expected_source_digest"]

    # 修改多笔报工中第 1 笔的 actual_end（虽未改变整项任务最晚完工时间，仍改变 report_facts）：原基线必返 409 stale_write
    with closing(open_test_connection(str(db_path))) as conn:
        case = LedgerCase(conn)
        case.command(
            "correct",
            r1["report_ref"],
            {
                "original_revision_ref": case.report_projection(r1["report_ref"]).revision_ref,
                "actual_end": "2026-09-09T08:38:00",
                "reason": "更正首笔完工时刻",
                "declared_operator": "李工",
            },
        )

    actual_stale = _transition(
        client,
        actual_ref,
        actual_basis2,
        "wb-b6-actual-end-stale-0001",
        "following",
        "更正单笔完工时刻必失效旧基线",
        None,
    )
    assert actual_stale.status_code == 409 and actual_stale.get_json()["error"]["code"] == "stale_write"
