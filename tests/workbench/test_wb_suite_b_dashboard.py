"""Domain B 收口套件（值班台/看板与交付投影域）：覆盖值班台列表/明细/跟进状态流转与回退原因拦截/
历史记录/幂等重放/快照漂移、值班台分析各分栏分页与口径一致、外协与缺料/停机异常聚合、
以及交期判定位与交付投影（DeliveryRequest）解析矩阵/拖期换算/保存行前后对比契约。"""

from __future__ import annotations

from contextlib import closing, contextmanager
from datetime import datetime
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Tuple

import pytest
from flask import g

from core.infrastructure.kernel_session import default_kernel_session
from core.models.batch import parse_stored_due_date
from core.models.duration import us_to_hours
from core.services.workbench.dashboard.facts import DashboardFacts
from core.services.workbench.facts.delivery_projection import (
    DeliveryBatch,
    DeliveryRequest,
    DeliveryTask,
    delivery_summary,
    empty_delivery_summary,
)
from core.shared.local_datetime import datetime_to_us
from core.shared.refs import new_ref
from data.repositories.schedule_version_archive_repo import (
    VERSION_HEAD_FIELDS,
    ScheduleVersionArchiveRepository,
    encode_version_batches,
)
from tests._support.schema_template import clone_schema_db
from tests._support.sqlite_connection import open_test_connection
from tests.workbench.wb_catalog_support import publish_official_plan
from tests.workbench.wb_web_api_support import seeded_db_path as seeded_db_path
from tests.workbench.wb_web_api_support import seeded_env as seeded_env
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
    risk_by_batch = {task["batch_id"]: exec_by_key[key]["risk_codes"] for key, task in tasks_by_key.items()}
    assert risk_by_batch == {"DB1": ["feedback_pending"], "DB-NODUE": []}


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
            "INSERT INTO Machines(machine_id, name, category, status, remark, team_id, created_at, updated_at) "
            "VALUES ('DM1', '数控车1', 'precision', 'active', '', 'T1', ?, ?)",
            (STAMP, STAMP),
        )
        conn.execute("INSERT INTO MachineOpTypes(machine_id, op_type_id) VALUES ('DM1', 'DT1')")
        conn.execute(
            "INSERT INTO Operators(operator_id, name, status, max_concurrent_machines, remark, team_id, created_at, updated_at) "
            "VALUES ('DO1', '李工', 'active', 1, '', 'T1', ?, ?)",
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
            "INSERT INTO BatchMaterials(id, batch_id, material_id, required_qty, available_qty, ready_status, "
            "reviewed_batch_quantity, quantity_review_required) VALUES (51, 'DB1', 'DMAT', 10, 2, 'no', NULL, 0)"
        )
        conn.execute(
            "INSERT INTO MachineDowntimes(id, machine_id, scope_type, scope_value, start_time, end_time, "
            "start_us, end_us, reason_code, reason_detail, status, created_at, updated_at) "
            "VALUES (61, 'DM1', 'machine', 'DM1', '2026-09-09 09:00:00', '2026-09-09 11:00:00', ?, ?, 'maintenance', '保养', 'active', ?, ?)",
            (datetime_to_us(datetime(2026, 9, 9, 9)), datetime_to_us(datetime(2026, 9, 9, 11)), STAMP, STAMP),
        )
        # 写入一个正式计划版本 v1 包含 DB1（已超交期且重叠停机）与 DB-NODUE（未指定交期）
        plan_ref = new_ref()
        conn.execute(
            "INSERT INTO ScheduleHistory (version, plan_ref, schedule_time, adopted_at, batch_count, op_count, "
            "request_key, declared_operator, application_operator, reason, source_kind, source_ref, source_label, "
            "run_ref, baseline_kind, baseline_captured_at, baseline_captured_task_count, material_policy_json, "
            "plan_start_time, plan_end_time, end_includes_point) "
            "VALUES (1, ?, '2026-09-09T08:00:00', '2026-09-08T12:00:00', 2, 2, 'seed-dash-v1', '调度员', 'tester', "
            "'seed', 'candidate_adoption', ?, 'seed', ?, 'admission_official', '2026-09-08T12:00:00', 0, "
            '\'{"start_date":"2026-09-09","end_date":"2026-09-30","ready_check":true,"material_strategy":"strict"}\', '
            "'2026-09-09T08:00:00', '2026-09-09T12:00:00', 0)",
            (plan_ref, new_ref(), new_ref()),
        )
        heads = []
        for bid in ("DB1", "DB-NODUE"):
            b = conn.execute(
                "SELECT r.ref AS batch_ref, b.batch_id, "
                + ", ".join("b." + c for c in VERSION_HEAD_FIELDS)
                + " FROM Batches b JOIN WorkbenchEntityRefs r ON r.kind='batch' AND r.active=1 AND r.entity_key=b.batch_id "
                "WHERE b.batch_id=?",
                (bid,),
            ).fetchone()
            h = {"batch_ref": b["batch_ref"], "batch_id": b["batch_id"]}
            for c in VERSION_HEAD_FIELDS:
                h[c] = b[c]
            heads.append(h)
        ScheduleVersionArchiveRepository(conn).create(1, encode_version_batches(heads), ())
        ot_ref = conn.execute(
            "SELECT ref FROM WorkbenchEntityRefs WHERE kind='op_type' AND entity_key='DT1' AND active=1"
        ).fetchone()[0]
        m_ref = conn.execute(
            "SELECT ref FROM WorkbenchEntityRefs WHERE kind='machine' AND entity_key='DM1' AND active=1"
        ).fetchone()[0]
        o_ref = conn.execute(
            "SELECT ref FROM WorkbenchEntityRefs WHERE kind='operator' AND entity_key='DO1' AND active=1"
        ).fetchone()[0]
        task_refs = []
        op_refs_map: Dict[str, Any] = {}
        for op_id, op_code, bid, prio, qty, s_iso, e_iso in (
            (31, "DOP1", "DB1", "urgent", 4, "2026-09-09T08:00:00", "2026-09-09T10:00:00"),
            (32, "DOP2", "DB-NODUE", "normal", 2, "2026-09-09T10:00:00", "2026-09-09T12:00:00"),
        ):
            tref = new_ref()
            task_refs.append(tref)
            op_ref = conn.execute(
                "SELECT ref FROM WorkbenchPlanSourceRefs WHERE active=1 AND source_key=?", (str(op_id),)
            ).fetchone()[0]
            op_refs_map[op_ref] = []
            conn.execute(
                "INSERT INTO Schedule (version, task_ref, op_id, op_code, operation_ref, start_time, end_time, "
                "start_us, end_us, is_point_event, batch_id, batch_priority, seq, op_type_name, op_type_ref, "
                "op_type_label, source, setup_us, unit_us, quantity, remaining_quantity, batch_quantity, "
                "quantity_basis, machine_id, machine_ref, machine_label, operator_id, operator_ref, operator_label, "
                "retention_reason, basis_kind, created_at) "
                "VALUES (1, ?, ?, ?, ?, ?, ?, ?, ?, 0, ?, ?, 1, '车削', ?, '车削', 'internal', 0, 1800000000, "
                "?, ?, ?, 'run_admission', 'DM1', ?, '数控车1', 'DO1', ?, '李工', 'none', 'planned', ?)",
                (
                    tref,
                    op_id,
                    op_code,
                    op_ref,
                    s_iso,
                    e_iso,
                    datetime_to_us(datetime.fromisoformat(s_iso)),
                    datetime_to_us(datetime.fromisoformat(e_iso)),
                    bid,
                    prio,
                    ot_ref,
                    qty,
                    qty,
                    qty,
                    m_ref,
                    o_ref,
                    STAMP,
                ),
            )
        import json

        conn.execute(
            "INSERT INTO ScheduleVersionRelations(version, predecessor_refs_json) VALUES (1, ?)",
            (json.dumps(op_refs_map),),
        )
        conn.execute(
            "INSERT INTO ScheduleCriticalChain(version, critical_task_refs_json, critical_edges_json) VALUES (1, ?, '[]')",
            (json.dumps([task_refs[0]]),),
        )
        assert not conn.execute("PRAGMA foreign_key_check").fetchall()
        conn.commit()
    return path, ()


def test_dashboard_list_detail_transition_backward_guard_history_and_replay(env: Tuple[Any, Path]) -> None:
    client, _ = env
    listed = client.get(ROOT)
    assert listed.status_code == 200, listed.get_json()
    ljson = listed.get_json()
    snap = ljson["meta"]["snapshot_ref"]
    items = ljson["data"]["items"]
    assert len(items) >= 1
    categories = {item["category"] for item in items}
    assert "delivery" in categories

    item = next(row for row in items if row["category"] == "delivery")
    url = f"{ROOT}/items/{item['item_ref']}"

    # 详情必须携带读快照，缺失返 400
    assert client.get(url).status_code == 400
    assert client.get(url, query_string={"snapshot_ref": snap}).status_code == 200

    # 前进到 following（允许不填 remark）并幂等重放
    fwd_body = {
        "request_key": "wb-suite-b-dash-fwd-0001",
        "write_token": item["write_context"]["write_token"],
        "input": {
            "target_status": "following",
            "owner": "调度员",
            "deadline": "2026-09-12",
            "action": "核对进度",
            "remark": None,
        },
    }
    fwd = client.post(url + "/transition", json=fwd_body)
    assert fwd.status_code == 200 and fwd.get_json()["result"] == "committed"
    assert client.post(url + "/transition", json=fwd_body).get_json()["replayed"] is True

    # 旧读快照因状态已变返 409 snapshot_stale
    assert client.get(url, query_string={"snapshot_ref": snap}).status_code == 409

    # 刷新快照继续前进到 resolved，再尝试空原因回退被 422 拦截，填原因后允许回退
    fresh = client.get(ROOT).get_json()
    fresh_snap = fresh["meta"]["snapshot_ref"]
    fresh_item = next(row for row in fresh["data"]["items"] if row["item_ref"] == item["item_ref"])
    assert fresh_item["handling"]["status"] == "following"

    res = client.post(
        url + "/transition",
        json={
            "request_key": "wb-suite-b-dash-res-0001",
            "write_token": fresh_item["write_context"]["write_token"],
            "input": {
                "target_status": "awaiting_verification",
                "owner": "调度员",
                "deadline": "2026-09-12",
                "action": "已协调",
                "remark": "完成",
            },
        },
    )
    assert res.status_code == 200, res.get_json()

    after_res = client.get(ROOT).get_json()
    res_item = next(row for row in after_res["data"]["items"] if row["item_ref"] == item["item_ref"])
    bad_back = client.post(
        url + "/transition",
        json={
            "request_key": "wb-suite-b-dash-back-bad",
            "write_token": res_item["write_context"]["write_token"],
            "input": {
                "target_status": "following",
                "owner": "调度员",
                "deadline": "2026-09-12",
                "action": "重查",
                "remark": "   ",
            },
        },
    )
    assert bad_back.status_code == 422 and bad_back.get_json()["error"]["code"] == "invalid_input"

    ok_back = client.post(
        url + "/transition",
        json={
            "request_key": "wb-suite-b-dash-back-ok1",
            "write_token": res_item["write_context"]["write_token"],
            "input": {
                "target_status": "following",
                "owner": "调度员",
                "deadline": "2026-09-12",
                "action": "重查",
                "remark": "客户复核",
            },
        },
    )
    assert ok_back.status_code == 200, ok_back.get_json()

    final_snap = client.get(ROOT).get_json()["meta"]["snapshot_ref"]
    hist = client.get(url + "/history", query_string={"snapshot_ref": final_snap})
    assert hist.status_code == 200 and len(hist.get_json()["data"]["history"]["items"]) == 3
    assert final_snap != fresh_snap


def test_dashboard_analysis_sections_and_stale_snapshot_binding(env: Tuple[Any, Path]) -> None:
    client, db_path = env
    install_wall_clock(client.application, lambda: ANALYSIS_CLOCK)
    tokens: Dict[str, str] = {}
    for section in ("delivery", "timeline", "actual", "material", "pressure"):
        resp = client.get(
            f"{ROOT}/analysis",
            query_string={"section": section, "page": 1, "size": 10},
        )
        assert resp.status_code == 200, (section, resp.get_json())
        body = resp.get_json()
        assert body["ok"] is True
        if section == "actual":
            _assert_actual_risk_codes(body["data"])
        snap = body["meta"]["snapshot_ref"]
        tokens[section] = snap
        # 用同一快照续读应 200 返回一致快照
        reread = client.get(
            f"{ROOT}/analysis",
            query_string={"section": section, "page": 1, "size": 10, "snapshot_ref": snap},
        )
        assert reread.status_code == 200 and reread.get_json()["meta"]["snapshot_ref"] == snap
        if section == "actual":
            _assert_actual_risk_codes(reread.get_json()["data"])

    # 底层批次数据变更后旧快照访问分析页应返回 409 snapshot_stale
    with closing(open_test_connection(str(db_path))) as conn:
        conn.execute("UPDATE Batches SET part_name='变更零件名' WHERE batch_id='DB1'")
        conn.commit()
    stale = client.get(
        f"{ROOT}/analysis",
        query_string={"section": "actual", "page": 1, "size": 10, "snapshot_ref": tokens["actual"]},
    )
    assert stale.status_code == 409 and stale.get_json()["error"]["code"] == "snapshot_stale"


def test_dashboard_analysis_consecutive_two_jumps_same_snapshot_and_error_priority(
    env: Tuple[Any, Path], monkeypatch: pytest.MonkeyPatch
) -> None:
    """连续两次底盘版本跳变时在第二次已验票读事务内同快照直接捕获：
    覆盖 4 个窄读分区（含 material 必须用请求 as_of 而非 _CHASSIS_EPOCH）、
    409 > 404 > 400 错误优先级、新底盘新增资源不提前 404、0 SAVEPOINT、事务内 0 Go 调用及槽/事务正常释放。"""
    client, db_path = env
    install_wall_clock(client.application, lambda: ANALYSIS_CLOCK)
    with closing(open_test_connection(str(db_path))) as writer:
        # 补齐 v1 未使用的第二台设备 DM2/人员 DO2（供新底盘新增资源验证）。
        writer.execute("BEGIN")
        writer.execute(
            "INSERT INTO Machines(machine_id, name, category, status, remark, team_id, created_at, updated_at) "
            "VALUES ('DM2', '数控车2', 'precision', 'active', '', 'T1', ?, ?)",
            (STAMP, STAMP),
        )
        writer.execute("INSERT INTO MachineOpTypes(machine_id, op_type_id) VALUES ('DM2', 'DT1')")
        writer.execute(
            "INSERT INTO Operators(operator_id, name, status, max_concurrent_machines, remark, team_id, created_at, updated_at) "
            "VALUES ('DO2', '张工', 'active', 1, '', 'T1', ?, ?)",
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
                "INSERT INTO BatchMaterials(id, batch_id, material_id, required_qty, available_qty, ready_status, "
                "reviewed_batch_quantity, quantity_review_required) VALUES (52, 'DB-PEND', 'DMAT', 10, 0, 'no', 2, 0)"
            )
            writer.execute(
                "INSERT INTO BatchMaterialArrivals(id, requirement_id, arrival_date, quantity) "
                "VALUES (71, 52, '2026-09-09', 10)"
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
            after_second_precheck_tx: Optional[Callable[[], None]] = None,
        ):
            savepoints: List[str] = []
            go_calls_in_tx = [0]
            slot_depth = [0]
            precheck_held: List[bool] = []
            micro_slot_entries = [0]
            in_micro = [False]
            tx_open_at_end: List[bool] = []
            traced_conns: List[Any] = []

            orig_precheck = DashboardFacts.precheck_binding
            orig_slot = PLAN_READ_SLOTS.slot
            orig_tx = analysis_route.TransactionManager.transaction
            kernel = default_kernel_session()
            orig_project = kernel.project

            def spy_precheck(conn, scope, binding, **kwargs):
                if conn not in traced_conns:
                    traced_conns.append(conn)
                    conn.set_trace_callback(lambda sql: savepoints.append(sql) if "SAVEPOINT" in sql.upper() else None)
                precheck_held.append(slot_depth[0] > 0)
                if len(precheck_held) == 1:
                    bump_base()
                elif len(precheck_held) == 2 and on_second_jump is None:
                    bump_base()
                return orig_precheck(conn, scope, binding, **kwargs)

            @contextmanager
            def spy_tx(self, *args, **kwargs):
                before_prechecks = len(precheck_held)
                with orig_tx(self, *args, **kwargs):
                    yield
                if before_prechecks == 1 and len(precheck_held) == 2 and after_second_precheck_tx is not None:
                    after_second_precheck_tx()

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

            orig_get_chassis = analysis_route.get_dashboard_plan_chassis
            chassis_calls = [0]

            def spy_get_chassis(*args, **kwargs):
                chassis = orig_get_chassis(*args, **kwargs)
                chassis_calls[0] += 1
                if chassis_calls[0] == 2 and on_second_jump is not None:
                    on_second_jump()
                return chassis

            with monkeypatch.context() as mp:
                mp.setattr(DashboardFacts, "precheck_binding", staticmethod(spy_precheck))
                mp.setattr(PLAN_READ_SLOTS, "slot", spy_slot)
                mp.setattr(analysis_route.TransactionManager, "transaction", spy_tx)
                mp.setattr(kernel, "project", spy_project)
                mp.setattr(analysis_route, "get_dashboard_plan_chassis", spy_get_chassis)
                in_micro[0] = True
                try:
                    resp = client.get(f"{ROOT}/analysis", query_string=query_string)
                finally:
                    in_micro[0] = False

            assert precheck_held == [True, True], f"期望两次底盘错配验票均持有读槽，实际 precheck_held={precheck_held}"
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

            # 离开双跳探针后携带返回的 snapshot_ref 走正常窄读，核对完整资源行与整个 days 逐项一致
            snap = body["meta"]["snapshot_ref"]
            normal = client.get(
                f"{ROOT}/analysis",
                query_string={
                    "section": "resource_days",
                    "resource_ref": expected_ref,
                    "page": 1,
                    "size": 10,
                    "snapshot_ref": snap,
                },
            )
            assert normal.status_code == 200, normal.get_json()
            normal_body = normal.get_json()
            assert normal_body["meta"]["snapshot_ref"] == snap
            assert normal_body["data"]["resources"] == data["resources"]

        # 1. material 分区：第二次底盘取完后才插入 DB-PEND，且第二次验票事务退出后立刻改小到料量；
        #    验证必须使用新鲜 facts 与同一读事务快照，且按固定业务时钟 as_of 读到 yes / [10.0]。
        def shrink_pending_arrival() -> None:
            writer.execute("UPDATE BatchMaterialArrivals SET quantity = 4 WHERE id = 71")
            writer.commit()

        mat_resp = run_with_two_jumps(
            {"section": "material", "page": 1, "size": 10},
            on_second_jump=add_pending,
            after_second_precheck_tx=shrink_pending_arrival,
        )
        assert writer.execute("SELECT quantity FROM BatchMaterialArrivals WHERE id = 71").fetchone()[0] == 4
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
        ("", "invalid", "unknown", "due_date_missing"),
        ("2026-02-30", "invalid", "unknown", "due_date_invalid"),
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
