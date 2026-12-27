"""Domain B 收口套件（正式计划、甘特、归档与读上下文域）：覆盖正式计划列表/工作台/任务/甘特图/产能/基线/导出、
多版本切换与历史版只读隔离、实际甘特工作台与导出（自制与外协口径）、公开令牌精确查找与快照防篡改契约。"""

from __future__ import annotations

import csv
import io
import json
from contextlib import closing
from datetime import datetime
from pathlib import Path
from typing import Any, Dict, List, Tuple

import openpyxl
import pytest

from core.services.workbench.dashboard import analysis
from core.shared.local_datetime import datetime_to_us
from core.shared.refs import new_ref
from data.repositories.schedule_version_archive_repo import (
    VERSION_HEAD_FIELDS,
    ScheduleVersionArchiveRepository,
    encode_deferred_operations,
    encode_version_batches,
)
from tests._support.schema_template import clone_schema_db
from tests._support.sqlite_connection import open_test_connection
from tests.workbench.wb_web_api_support import seeded_db_path as seeded_db_path
from tests.workbench.wb_web_api_support import seeded_env as seeded_env

API = "/api/workbench/v1"
STAMP = "2026-09-08 12:00:00"


def _write_plan_version(
    conn: Any,
    version: int,
    op_rows: List[Tuple[int, str, str, str, int, str, str, str]],
) -> str:
    """写入完整符合归档契约的正式计划版本（ScheduleHistory + VersionBatches + Schedule + Relations + CriticalChain）。"""
    plan_ref = new_ref()
    start_iso = min(row[5] for row in op_rows)
    end_iso = max(row[6] for row in op_rows)
    batch_ids = sorted({row[2] for row in op_rows})
    conn.execute(
        "INSERT INTO ScheduleHistory (version, plan_ref, schedule_time, adopted_at, batch_count, op_count, "
        "request_key, declared_operator, application_operator, reason, source_kind, source_ref, source_label, "
        "run_ref, baseline_kind, baseline_captured_at, baseline_captured_task_count, material_policy_json, "
        "plan_start_time, plan_end_time, end_includes_point) "
        "VALUES (?, ?, ?, '2026-09-08T12:00:00', ?, ?, ?, '调度员', 'tester', 'seed', 'candidate_adoption', ?, "
        "'seed', ?, 'admission_official', '2026-09-08T12:00:00', 0, "
        '\'{"start_date":"2026-09-09","end_date":"2026-09-30","ready_check":true,"material_strategy":"strict"}\', '
        "?, ?, 0)",
        (
            version,
            plan_ref,
            start_iso,
            len(batch_ids),
            len(op_rows),
            f"seed-plan-v{version}",
            new_ref(),
            new_ref(),
            start_iso,
            end_iso,
        ),
    )
    heads = []
    for bid in batch_ids:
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
    ScheduleVersionArchiveRepository(conn).create(version, encode_version_batches(heads), ())

    m_ref = conn.execute(
        "SELECT ref FROM WorkbenchEntityRefs WHERE kind='machine' AND entity_key='PM1' AND active=1"
    ).fetchone()[0]
    o_ref = conn.execute(
        "SELECT ref FROM WorkbenchEntityRefs WHERE kind='operator' AND entity_key='PO1' AND active=1"
    ).fetchone()[0]
    s_ref = conn.execute(
        "SELECT ref FROM WorkbenchEntityRefs WHERE kind='supplier' AND entity_key='PS1' AND active=1"
    ).fetchone()[0]
    ot_in = conn.execute(
        "SELECT ref FROM WorkbenchEntityRefs WHERE kind='op_type' AND entity_key='PT-IN' AND active=1"
    ).fetchone()[0]
    ot_ext = conn.execute(
        "SELECT ref FROM WorkbenchEntityRefs WHERE kind='op_type' AND entity_key='PT-EXT' AND active=1"
    ).fetchone()[0]

    task_refs: List[str] = []
    op_rel: Dict[str, List[str]] = {}
    prev_by_batch: Dict[str, str] = {}
    for op_id, op_code, bid, src, seq, s_iso, e_iso, prio in op_rows:
        tref = new_ref()
        task_refs.append(tref)
        op_ref = conn.execute(
            "SELECT ref FROM WorkbenchPlanSourceRefs WHERE active=1 AND source_key=?", (str(op_id),)
        ).fetchone()[0]
        preds = [prev_by_batch[bid]] if bid in prev_by_batch else []
        op_rel[op_ref] = preds
        prev_by_batch[bid] = op_ref
        is_ext = src == "external"
        conn.execute(
            "INSERT INTO Schedule (version, task_ref, op_id, op_code, operation_ref, start_time, end_time, "
            "start_us, end_us, is_point_event, batch_id, batch_priority, seq, op_type_name, op_type_ref, "
            "op_type_label, source, setup_us, unit_us, quantity, remaining_quantity, batch_quantity, "
            "quantity_basis, machine_id, machine_ref, machine_label, operator_id, operator_ref, operator_label, "
            "supplier_id, supplier_ref, supplier_label, retention_reason, basis_kind, created_at) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, 0, ?, ?, ?, ?, ?, ?, ?, ?, ?, 4, 4, 4, 'run_admission', "
            "?, ?, ?, ?, ?, ?, ?, ?, ?, 'none', 'planned', ?)",
            (
                version,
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
                seq,
                "热处理" if is_ext else "车削",
                ot_ext if is_ext else ot_in,
                "热处理" if is_ext else "车削",
                src,
                None if is_ext else 0,
                None if is_ext else 1800000000,
                None if is_ext else "PM1",
                None if is_ext else m_ref,
                None if is_ext else "数控车1",
                None if is_ext else "PO1",
                None if is_ext else o_ref,
                None if is_ext else "周工",
                "PS1" if is_ext else None,
                s_ref if is_ext else None,
                "外协厂1" if is_ext else None,
                STAMP,
            ),
        )
    conn.execute(
        "INSERT INTO ScheduleVersionRelations(version, predecessor_refs_json) VALUES (?, ?)",
        (version, json.dumps(op_rel)),
    )
    conn.execute(
        "INSERT INTO ScheduleCriticalChain(version, critical_task_refs_json, critical_edges_json) VALUES (?, ?, '[]')",
        (version, json.dumps([task_refs[0]])),
    )
    return plan_ref


@pytest.fixture(scope="module")
def seeded_db(tmp_path_factory: pytest.TempPathFactory) -> Tuple[Path, Tuple[str, str]]:
    path = clone_schema_db(tmp_path_factory.mktemp("seed") / "template.db")
    with closing(open_test_connection(str(path))) as conn:
        conn.execute("BEGIN")
        conn.execute(
            "INSERT INTO OpTypes(op_type_id, name, category, remark, created_at) VALUES "
            "('PT-IN', '车削', 'internal', '', ?), ('PT-EXT', '热处理', 'external', '', ?)",
            (STAMP, STAMP),
        )
        conn.execute(
            "INSERT INTO Machines(machine_id, name, category, status, remark, created_at, updated_at) "
            "VALUES ('PM1', '数控车1', 'precision', 'active', '', ?, ?)",
            (STAMP, STAMP),
        )
        conn.execute("INSERT INTO MachineOpTypes(machine_id, op_type_id) VALUES ('PM1', 'PT-IN')")
        conn.execute(
            "INSERT INTO Operators(operator_id, name, status, max_concurrent_machines, remark, created_at, updated_at) "
            "VALUES ('PO1', '周工', 'active', 1, '', ?, ?)",
            (STAMP, STAMP),
        )
        conn.execute(
            "INSERT INTO OperatorMachine(id, operator_id, machine_id, skill_level, is_primary, created_at) "
            "VALUES (11, 'PO1', 'PM1', 'expert', 'yes', ?)",
            (STAMP,),
        )
        conn.execute(
            "INSERT INTO Suppliers(supplier_id, name, default_ext_us, status, remark, created_at) "
            "VALUES ('PS1', '外协厂1', 86400000000, 'active', '', ?)",
            (STAMP,),
        )
        conn.execute(
            "INSERT INTO Parts(part_no, part_name, route_raw, route_parsed, remark, "
            "route_confirmed_at, source_confirmed_at, hours_confirmed_at, created_at, updated_at) "
            "VALUES ('PP1', '齿轮轴', '车削-热处理', 'yes', '', ?, ?, ?, ?, ?)",
            (STAMP, STAMP, STAMP, STAMP, STAMP),
        )
        conn.execute(
            "INSERT INTO Batches(batch_id, part_no, part_name, quantity, due_date, priority, ready_status, "
            "remark, pinned, created_at, updated_at) VALUES "
            "('PB1', 'PP1', '齿轮轴', 4, '2026-09-20', 'urgent', 'yes', '', 0, ?, ?), "
            "('PB2', 'PP1', '齿轮轴', 4, '2026-09-20', 'normal', 'yes', '', 0, ?, ?)",
            (STAMP, STAMP, STAMP, STAMP),
        )
        conn.execute(
            "INSERT INTO BatchOperations(id, op_code, batch_id, seq, op_type_id, op_type_name, source, "
            "machine_id, operator_id, supplier_id, setup_us, unit_us, ext_us, created_at) VALUES "
            "(41, 'PB1_01', 'PB1', 1, 'PT-IN', '车削', 'internal', 'PM1', 'PO1', NULL, 0, 1800000000, NULL, ?), "
            "(42, 'PB1_02', 'PB1', 2, 'PT-EXT', '热处理', 'external', NULL, NULL, 'PS1', NULL, NULL, 86400000000, ?), "
            "(43, 'PB2_01', 'PB2', 1, 'PT-IN', '车削', 'internal', 'PM1', 'PO1', NULL, 0, 1800000000, NULL, ?), "
            "(44, 'PB2_02', 'PB2', 2, 'PT-EXT', '热处理', 'external', NULL, NULL, 'PS1', NULL, NULL, 86400000000, ?)",
            (STAMP, STAMP, STAMP, STAMP),
        )
        p1 = _write_plan_version(
            conn,
            1,
            [
                (41, "PB1_01", "PB1", "internal", 1, "2026-09-09T08:00:00", "2026-09-09T10:00:00", "urgent"),
            ],
        )
        p2 = _write_plan_version(
            conn,
            2,
            [
                (41, "PB1_01", "PB1", "internal", 1, "2026-09-09T08:00:00", "2026-09-09T10:00:00", "urgent"),
                (42, "PB1_02", "PB1", "external", 2, "2026-09-09T10:00:00", "2026-09-10T10:00:00", "urgent"),
                (43, "PB2_01", "PB2", "internal", 1, "2026-09-09T10:00:00", "2026-09-09T12:00:00", "normal"),
                (44, "PB2_02", "PB2", "external", 2, "2026-09-09T12:00:00", "2026-09-10T12:00:00", "normal"),
            ],
        )
        assert not conn.execute("PRAGMA foreign_key_check").fetchall()
        conn.commit()
    return path, (p1, p2)


def test_official_plan_list_workspace_tasks_gantt_capacity_baseline_export(env: Tuple[Any, Path, str, str]) -> None:
    client, db_path, p1, p2 = env
    # 1) 计划列表按版本展示全部正式版
    plans = client.get(f"{API}/plans")
    assert plans.status_code == 200, plans.get_json()
    plan_refs = {row["plan_ref"] for row in plans.get_json()["data"]["plans"]}
    assert {p1, p2} <= plan_refs

    # 2) v2 工作台、任务、甘特图、产能、基线与导出全部贯通；子端点缺 snapshot_ref 返 400
    ws = client.get(f"{API}/plans/{p2}/workspace")
    assert ws.status_code == 200, ws.get_json()
    ws_json = ws.get_json()
    snap = ws_json["meta"]["snapshot_ref"]
    ws_data = ws_json["data"]
    assert ws_data["gantt_graph"]["state"] == "available"
    assert ws_data["gantt_graph"]["node_count"] == 4
    assert client.get(f"{API}/plans/{p2}/tasks").status_code == 400

    tasks = client.get(f"{API}/plans/{p2}/tasks", query_string={"snapshot_ref": snap})
    assert tasks.status_code == 200 and len(tasks.get_json()["data"]["tasks"]) == 4

    graph = client.get(f"{API}/plans/{p2}/gantt-graph", query_string={"snapshot_ref": snap})
    assert graph.status_code == 200
    gdata = graph.get_json()["data"]["gantt_graph"]
    assert len(gdata["nodes"]) == 4
    assert any(node.get("predecessor_operation_refs") for node in gdata["nodes"])
    assert all("reservation" not in node for node in gdata["nodes"])

    cap = client.get(f"{API}/plans/{p2}/capacity", query_string={"snapshot_ref": snap})
    assert cap.status_code == 200 and cap.get_json()["ok"] is True
    cap_cal = cap.get_json()["data"]["calendar"]
    assert cap_cal["state"] == "available"
    with closing(open_test_connection(str(db_path))) as conn:
        pm1_ref = conn.execute(
            "SELECT ref FROM WorkbenchEntityRefs WHERE kind='machine' AND entity_key='PM1' AND active=1"
        ).fetchone()[0]
        po1_ref = conn.execute(
            "SELECT ref FROM WorkbenchEntityRefs WHERE kind='operator' AND entity_key='PO1' AND active=1"
        ).fetchone()[0]
    cal_by_ref = {row["resource_ref"]: row for row in cap_cal["resources"]}
    assert set(cal_by_ref) == {pm1_ref, po1_ref}
    assert (cal_by_ref[pm1_ref]["kind"], cal_by_ref[pm1_ref]["state"]) == ("machine", "available")
    assert (cal_by_ref[po1_ref]["kind"], cal_by_ref[po1_ref]["state"]) == ("operator", "available")
    assert cal_by_ref[pm1_ref]["windows"] and cal_by_ref[po1_ref]["windows"]

    base = client.get(f"{API}/plans/{p2}/baseline", query_string={"snapshot_ref": snap})
    assert base.status_code == 200 and base.get_json()["ok"] is True
    base_data = base.get_json()["data"]
    assert base_data["state"] == "unavailable" and base_data["reason_code"] == "no_adoption_baseline"

    exp = client.get(f"{API}/plans/{p2}/export", query_string={"format": "csv", "snapshot_ref": snap})
    assert exp.status_code == 200 and "PB1" in exp.data.decode("utf-8-sig")

    # 3) 历史版本 v1 独立可读（仅 1 道工序）且非法 plan_ref 返 404
    ws_v1 = client.get(f"{API}/plans/{p1}/workspace")
    assert ws_v1.status_code == 200 and ws_v1.get_json()["data"]["gantt_graph"]["node_count"] == 1
    assert client.get(f"{API}/plans/{'0' * 48}/workspace").status_code == 404


def test_actual_gantt_workspace_and_export_with_real_reports(env: Tuple[Any, Path, str, str]) -> None:
    client, db_path, _, p2 = env
    with closing(open_test_connection(str(db_path))) as conn:
        m_ref = conn.execute(
            "SELECT ref FROM WorkbenchEntityRefs WHERE kind='machine' AND entity_key='PM1' AND active=1"
        ).fetchone()[0]
        o_ref = conn.execute(
            "SELECT ref FROM WorkbenchEntityRefs WHERE kind='operator' AND entity_key='PO1' AND active=1"
        ).fetchone()[0]

    # 读现场工作台拿合法写票并提交自制报工
    tasks_resp = client.post(f"{API}/execution/tasks", json={})
    assert tasks_resp.status_code == 200, tasks_resp.get_json()
    in_task = next(
        r for r in tasks_resp.get_json()["data"]["tasks"] if r["batch_id"] == "PB1" and r["source"] == "internal"
    )
    detail_resp = client.post(
        f"{API}/execution/tasks/{in_task['task_ref']}",
        json={"plan_ref": in_task["plan_ref"]},
    )
    assert detail_resp.status_code == 200, detail_resp.get_json()
    write_ctx = detail_resp.get_json()["data"]["task"]["execution"]["write_context"]
    rep = client.post(
        f"{API}/execution/tasks/{in_task['task_ref']}/reports",
        json={
            "request_key": "wb-suite-b-gantt-rep-001",
            "write_token": write_ctx["write_token"],
            "input": {
                "actual_start": "2026-09-09T08:00:00",
                "actual_end": "2026-09-09T09:30:00",
                "completed_quantity": 3,
                "effective_processing_hours": 1.5,
                "actual_machine_ref": m_ref,
                "actual_operator_ref": o_ref,
                "remark": "gantt-actual",
            },
        },
    )
    assert rep.status_code == 200, rep.get_json()

    def assert_actual_reservations(
        gantt_graph: Dict[str, Any],
        *,
        expected_nodes: List[Tuple[str, int]],
    ) -> None:
        nodes = gantt_graph["nodes"]
        assert sorted((node["batch_id"], node["sequence"]) for node in nodes) == expected_nodes
        by_seq = {node["sequence"]: node for node in nodes if node["batch_id"] == "PB1"}
        assert set(by_seq) == {1, 2}
        internal_node = by_seq[1]
        assert internal_node["task_ref"] == in_task["task_ref"]
        assert internal_node["operation_ref"] == in_task["operation_ref"]
        assert internal_node["reservation"] == {
            "start": "2026-09-09T08:00:00",
            "end": "2026-09-09T10:00:00",
            "machine_ref": m_ref,
            "operator_ref": o_ref,
            "retention_reason": "none",
        }
        external_node = by_seq[2]
        assert external_node["reservation"] == {
            "start": "2026-09-09T10:00:00",
            "end": "2026-09-10T10:00:00",
            "machine_ref": None,
            "operator_ref": None,
            "retention_reason": "none",
        }

    ag = client.post(
        f"{API}/actual-gantt",
        json={"plan_ref": p2},
    )
    assert ag.status_code == 200, ag.get_json()
    ag_json = ag.get_json()
    assert len(ag_json["data"]["items"]) >= 1
    assert_actual_reservations(
        ag_json["data"]["gantt_graph"],
        expected_nodes=[("PB1", 1), ("PB1", 2), ("PB2", 1), ("PB2", 2)],
    )

    ag_narrow = client.post(
        f"{API}/actual-gantt",
        json={"plan_ref": p2, "batch_ids": ["PB1"]},
    )
    assert ag_narrow.status_code == 200, ag_narrow.get_json()
    assert_actual_reservations(
        ag_narrow.get_json()["data"]["gantt_graph"],
        expected_nodes=[("PB1", 1), ("PB1", 2)],
    )

    ag_pb2 = client.post(
        f"{API}/actual-gantt",
        json={"plan_ref": p2, "batch_ids": ["PB2"]},
    )
    assert ag_pb2.status_code == 200, ag_pb2.get_json()
    pb2_nodes = ag_pb2.get_json()["data"]["gantt_graph"]["nodes"]
    assert sorted((node["batch_id"], node["sequence"]) for node in pb2_nodes) == [
        ("PB1", 1),
        ("PB2", 1),
        ("PB2", 2),
    ]

    ag_exp = client.post(
        f"{API}/actual-gantt/export",
        json={"plan_ref": p2, "format": "csv", "snapshot_ref": ag_json["meta"]["snapshot_ref"]},
    )
    assert ag_exp.status_code == 200
    exp_rows = list(csv.DictReader(io.StringIO(ag_exp.data.decode("utf-8-sig"))))
    pb1_turn = [row for row in exp_rows if row["批次"] == "PB1" and row["工序"] == "1 车削"]
    assert len(pb1_turn) == 1
    assert (
        pb1_turn[0]["计划应做"],
        pb1_turn[0]["本次数量"],
        pb1_turn[0]["剩余数量"],
        pb1_turn[0]["有效工时（小时）"],
        pb1_turn[0]["备注"],
    ) == ("4", "3", "1", "1.5", "gantt-actual")


def test_utilization_frozen_segments_downtime_and_actual_gantt_in_use_isolation(
    env: Tuple[Any, Path, str, str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """B01+B02+actual_gantt：默认窗走 selected_window_days、冻结实占+计划余段同工序去重、停机与当前实际甘特排除已撤出批次。"""
    from tests.workbench.wb_catalog_support import publish_official_plan
    from tests.workbench.wb_web_api_support import delete_batch, withdraw_batch

    client, db_path, p1, p2 = env
    # 撤出 PB2 前先取两张报表的快照票，撤出后两票均须因正式版在用底盘变化报 409 snapshot_stale。
    util_v2_snap = client.get(f"{API}/reports/utilization").get_json()["meta"]["snapshot_ref"]
    dt_v2_snap = client.get(f"{API}/reports/downtime").get_json()["meta"]["snapshot_ref"]

    with closing(open_test_connection(str(db_path))) as conn:
        withdraw_batch(conn, "PB2")
        conn.commit()

    for path, snap in ((f"{API}/reports/utilization", util_v2_snap), (f"{API}/reports/downtime", dt_v2_snap)):
        stale = client.get(path, query_string={"snapshot_ref": snap})
        assert stale.status_code == 409 and stale.get_json()["error"]["code"] == "snapshot_stale"

    with closing(open_test_connection(str(db_path))) as conn:
        conn.execute(
            "INSERT INTO MachineDowntimes(downtime_ref,machine_id,start_time,end_time,"
            "start_us,end_us,reason_code,status) VALUES (?,'PM1',"
            "'2026-09-09 10:00:00','2026-09-09 12:00:00',?,?,'maintenance','active')",
            (new_ref(), datetime_to_us(datetime(2026, 9, 9, 10)), datetime_to_us(datetime(2026, 9, 9, 12))),
        )
        conn.commit()

    ag_cur = client.post(f"{API}/actual-gantt", json={"plan_ref": p2})
    assert ag_cur.status_code == 200
    assert {item["task"]["batch_id"] for item in ag_cur.get_json()["data"]["items"]} == {"PB1"}
    ag_hist = client.post(f"{API}/actual-gantt", json={"plan_ref": p1})
    assert ag_hist.status_code == 200 and len(ag_hist.get_json()["data"]["items"]) == 1

    dt_resp = client.get(f"{API}/reports/downtime")
    assert dt_resp.status_code == 200, dt_resp.get_json()
    dt_row = next(r for r in dt_resp.get_json()["data"]["rows"] if "PM1" in r["resource_label"])
    assert (dt_row["downtime_hours"], dt_row["schedule_overlap_hours"], dt_row["schedule_overlap_count"]) == (
        2.0,
        0.0,
        0,
    )

    # 构造 v3：PB1_01 含两段冻结实占（9/9 PM1 08:00-09:30 与 PM2 09:30-10:30）+ 计划余段（9/10 PM2 08:00-10:00），
    # 撤出 PB2 同在 Schedule 中但不计入利用率；v3 发布后回看实际含 PB2 的历史版 v2（p2）须完整保留 PB1 与 PB2。
    with closing(open_test_connection(str(db_path))) as conn:
        conn.execute(
            "INSERT INTO Machines(machine_id,name,category,status,remark,created_at,updated_at) "
            "VALUES ('PM2','立加二号','precision','active','', ?, ?)",
            (STAMP, STAMP),
        )
        conn.execute("INSERT INTO MachineOpTypes(machine_id,op_type_id) VALUES ('PM2','PT-IN')")
        conn.execute(
            "INSERT INTO Operators(operator_id,name,status,max_concurrent_machines,created_at,updated_at) "
            "VALUES ('PO2','李四','active',1,?,?)",
            (STAMP, STAMP),
        )
        conn.execute("INSERT INTO OperatorMachine(operator_id,machine_id,is_primary) VALUES ('PO2','PM2','yes')")
        conn.execute(
            "INSERT INTO WorkCalendar(date,day_type,efficiency_bp,allow_normal,allow_urgent,periods_json,remark) "
            "VALUES ('2026-09-10','workday',10000,'yes','yes','[{\"start\":\"08:00\",\"end\":\"16:00\"}]','')"
        )
        publish_official_plan(
            conn,
            3,
            [
                {
                    "op_id": 41,
                    "machine_id": "PM2",
                    "operator_id": "PO2",
                    "start_time": "2026-09-10T08:00:00",
                    "end_time": "2026-09-10T10:00:00",
                    "retention_reason": "wip_continuation",
                },
                {
                    "op_id": 43,
                    "machine_id": "PM1",
                    "operator_id": "PO1",
                    "start_time": "2026-09-10T10:00:00",
                    "end_time": "2026-09-10T12:00:00",
                },
            ],
        )
        conn.execute(
            "UPDATE ScheduleHistory SET plan_start_time='2026-09-09T08:00:00', plan_end_time='2026-09-10T12:00:00' "
            "WHERE version=3"
        )
        op41_ref = conn.execute("SELECT operation_ref FROM Schedule WHERE version=3 AND op_id=41").fetchone()[0]
        res_refs = {
            (r[0], r[1]): r[2]
            for r in conn.execute(
                "SELECT kind, entity_key, ref FROM WorkbenchEntityRefs "
                "WHERE active=1 AND ((kind='machine' AND entity_key IN ('PM1','PM2')) "
                "OR (kind='operator' AND entity_key IN ('PO1','PO2')))"
            )
        }
        conn.executemany(
            "INSERT INTO ScheduleFrozenSegments(version,operation_ref,segment_index,start_us,end_us,"
            "machine_ref,machine_label,operator_ref,operator_label,report_ref) VALUES (3,?,?,?,?,?,?,?,?,?)",
            [
                (
                    op41_ref,
                    0,
                    datetime_to_us(datetime(2026, 9, 9, 8)),
                    datetime_to_us(datetime(2026, 9, 9, 9, 30)),
                    res_refs[("machine", "PM1")],
                    "数控车一号",
                    res_refs[("operator", "PO1")],
                    "张三",
                    new_ref(),
                ),
                (
                    op41_ref,
                    1,
                    datetime_to_us(datetime(2026, 9, 9, 9, 30)),
                    datetime_to_us(datetime(2026, 9, 9, 10, 30)),
                    res_refs[("machine", "PM2")],
                    "立加二号",
                    res_refs[("operator", "PO2")],
                    "李四",
                    new_ref(),
                ),
            ],
        )
        conn.commit()
        withdraw_batch(conn, "PB2")
        conn.commit()

    # 逐日明细保留历史换机、换人的实占。PM2/PO2 的实占与计划同属一道任务，每页只读它一次。
    scanned = []
    prepare = analysis.prepare_resource_days_narrow

    def track_tasks(tasks, **kwargs):
        scanned.append([task.batch_id for task in tasks])
        return prepare(tasks, **kwargs)

    monkeypatch.setattr(analysis, "prepare_resource_days_narrow", track_tasks)
    for key, outside, batches in (
        (("machine", "PM1"), 0.5, ["PB1", "PB2"]),
        (("operator", "PO1"), 0.5, ["PB1", "PB2"]),
        (("machine", "PM2"), 0.0, ["PB1"]),
        (("operator", "PO2"), 0.0, ["PB1"]),
    ):
        query = {"section": "resource_days", "resource_ref": res_refs[key], "size": 1}
        for number, expected in enumerate((("2026-09-09", 1.0, outside), ("2026-09-10", 2.0, 0.0)), 1):
            scanned.clear()
            response = client.get(f"{API}/dashboard/analysis", query_string=dict(query, page=number))
            assert response.status_code == 200, response.get_json()
            body = response.get_json()
            query["snapshot_ref"] = body["meta"]["snapshot_ref"]
            (day,) = body["data"]["resources"][0]["days"]
            assert (day["date"], day["occupied_hours"], day["outside_calendar_hours"]) == expected
            assert scanned == [batches]

    # v3 成为当前正式版后，回看历史版 v2（p2）须完整包含 PB1 与 PB2（不误套当前版在用过滤）。
    ag_v2_hist = client.post(f"{API}/actual-gantt", json={"plan_ref": p2})
    assert ag_v2_hist.status_code == 200
    assert {item["task"]["batch_id"] for item in ag_v2_hist.get_json()["data"]["items"]} == {"PB1", "PB2"}

    # 仅查 9/9 单日窗口（计划余段在 9/10，仅冻结实占段与 9/9 相交）须命中两台设备冻结负荷。
    day9 = client.get(
        f"{API}/reports/utilization", query_string={"window_date_from": "2026-09-09", "window_date_to": "2026-09-09"}
    ).get_json()["data"]
    day9_by_label = {r["resource_label"]: r for r in day9["rows"] if r["resource_kind"] == "machine"}
    assert (
        day9_by_label["PM1 · 数控车一号"]["hours"],
        day9_by_label["PM1 · 数控车一号"]["outside_calendar_hours"],
        day9_by_label["PM1 · 数控车一号"]["task_count"],
    ) == (1.0, 0.5, 1)
    assert (day9_by_label["PM2 · 立加二号"]["hours"], day9_by_label["PM2 · 立加二号"]["task_count"]) == (1.0, 1)

    util = client.get(f"{API}/reports/utilization")
    assert util.status_code == 200, util.get_json()
    util_json = util.get_json()
    udata = util_json["data"]
    assert (udata["scope"]["window_date_from"], udata["scope"]["window_date_to"]) == ("2026-09-09", "2026-09-10")
    by_label = {r["resource_label"]: r for r in udata["rows"] if r["resource_kind"] == "machine"}
    assert (
        by_label["PM1 · 数控车一号"]["hours"],
        by_label["PM1 · 数控车一号"]["outside_calendar_hours"],
        by_label["PM1 · 数控车一号"]["task_count"],
    ) == (1.0, 0.5, 1)
    assert (by_label["PM2 · 立加二号"]["hours"], by_label["PM2 · 立加二号"]["task_count"]) == (3.0, 1)

    # B01：PB2 在 v3 已撤出，重取两表新票后再删除 PB2（改 batch_operations），两表续读仍返回 200。
    util_snap = util_json["meta"]["snapshot_ref"]
    dt_snap = client.get(f"{API}/reports/downtime").get_json()["meta"]["snapshot_ref"]
    with closing(open_test_connection(str(db_path))) as conn:
        delete_batch(conn, "PB2")
        conn.commit()
    assert client.get(f"{API}/reports/utilization", query_string={"snapshot_ref": util_snap}).status_code == 200
    assert client.get(f"{API}/reports/downtime", query_string={"snapshot_ref": dt_snap}).status_code == 200


def test_public_token_exact_lookup_and_padded_snapshot_rejection(env: Tuple[Any, Path, str, str]) -> None:
    client, _, _, p2 = env
    ws = client.get(f"{API}/plans/{p2}/workspace")
    assert ws.status_code == 200
    snap = ws.get_json()["meta"]["snapshot_ref"]
    # 首尾带空白的 snapshot_ref 必须按 snapshot_stale 拒绝，绝不悄悄 strip 放行
    for padded in (" " + snap, snap + " ", "\t" + snap):
        bad = client.get(f"{API}/plans/{p2}/workspace", query_string={"snapshot_ref": padded})
        assert bad.status_code == 409 and bad.get_json()["error"]["code"] == "snapshot_stale"
    # 原精确 snapshot_ref 仍然有效
    assert client.get(f"{API}/plans/{p2}/workspace", query_string={"snapshot_ref": snap}).status_code == 200


def test_official_plan_csv_appends_zero_task_delivery_batches(env: Tuple[Any, Path, str, str]) -> None:
    """正式计划含无任务交付批次时：CSV 追加 30 列差集行并计入 X-Workbench-Row-Count，XLSX 主表仅含任务、批次超期核对含全部批次。"""
    client, db_path, _, _ = env
    with closing(open_test_connection(str(db_path))) as conn:
        conn.execute(
            "INSERT INTO Batches(batch_id, part_no, part_name, quantity, due_date, priority, ready_status, "
            "remark, pinned, created_at, updated_at) VALUES "
            "('PB-ZERO', 'PP1', '齿轮轴', 4, '2026-09-10', 'normal', 'no', '', 0, ?, ?)",
            (STAMP, STAMP),
        )
        conn.execute(
            "INSERT INTO BatchOperations(id, op_code, batch_id, seq, op_type_id, op_type_name, source, "
            "machine_id, operator_id, supplier_id, setup_us, unit_us, ext_us, created_at) VALUES "
            "(45, 'PB-ZERO_01', 'PB-ZERO', 1, 'PT-IN', '车削', 'internal', 'PM1', 'PO1', NULL, 0, 1800000000, NULL, ?)",
            (STAMP,),
        )
        p3 = _write_plan_version(
            conn,
            3,
            [(41, "PB1_01", "PB1", "internal", 1, "2026-09-09T08:00:00", "2026-09-09T10:00:00", "urgent")],
        )
        # 在 V3 归档批次头与待料工序中纳入无任务批次 PB-ZERO（对应整批待料未排场景）。
        b = conn.execute(
            "SELECT r.ref AS batch_ref, b.batch_id, "
            + ", ".join("b." + c for c in VERSION_HEAD_FIELDS)
            + " FROM Batches b JOIN WorkbenchEntityRefs r ON r.kind='batch' AND r.active=1 AND r.entity_key=b.batch_id "
            "WHERE b.batch_id='PB-ZERO'"
        ).fetchone()
        zero_head = {"batch_ref": b["batch_ref"], "batch_id": b["batch_id"]}
        for c in VERSION_HEAD_FIELDS:
            zero_head[c] = b[c]
        zero_op_ref = conn.execute(
            "SELECT ref FROM WorkbenchPlanSourceRefs WHERE active=1 AND source_key='45'"
        ).fetchone()[0]
        ot_in = conn.execute(
            "SELECT ref FROM WorkbenchEntityRefs WHERE kind='op_type' AND entity_key='PT-IN' AND active=1"
        ).fetchone()[0]
        deferred_row = {
            "operation_ref": zero_op_ref,
            "op_code": "PB-ZERO_01",
            "batch_ref": b["batch_ref"],
            "batch_id": "PB-ZERO",
            "seq": 1,
            "piece_id": None,
            "op_type_name": "车削",
            "op_type_ref": ot_in,
            "op_type_label": "车削",
            "source": "internal",
            "setup_us": 0,
            "unit_us": 1800000000,
            "ext_us": None,
            "quantity": 4,
            "batch_quantity": 4,
            "quantity_basis": "run_admission",
            "quantity_reason": "",
            "supplier_id": None,
            "supplier_ref": None,
            "supplier_label": None,
            "reason": "material_not_ready",
        }
        ScheduleVersionArchiveRepository(conn).create(
            3, encode_version_batches([zero_head]), encode_deferred_operations([deferred_row])
        )
        conn.execute("UPDATE ScheduleHistory SET batch_count=2 WHERE version=3")
        conn.commit()

    ws = client.get(f"{API}/plans/{p3}/workspace")
    assert ws.status_code == 200, ws.get_json()
    snap = ws.get_json()["meta"]["snapshot_ref"]

    csv_resp = client.get(f"{API}/plans/{p3}/export", query_string={"format": "csv", "snapshot_ref": snap})
    assert csv_resp.status_code == 200
    assert csv_resp.headers["X-Workbench-Row-Count"] == "2"
    rows = list(csv.reader(io.StringIO(csv_resp.data.decode("utf-8-sig"))))
    assert len(rows[0]) == 30 and len(rows) == 3
    assert [row[0] for row in rows[1:]] == ["PB1", "PB-ZERO"]
    zero_row = rows[2]
    assert len(zero_row) == 30
    assert zero_row[1:12] == [""] * 11

    xlsx_resp = client.get(f"{API}/plans/{p3}/export", query_string={"format": "xlsx", "snapshot_ref": snap})
    assert xlsx_resp.status_code == 200
    assert xlsx_resp.headers["X-Workbench-Row-Count"] == "1"
    wb = openpyxl.load_workbook(io.BytesIO(xlsx_resp.data), read_only=True, data_only=True)
    try:
        task_rows = list(wb["计划任务"].iter_rows(values_only=True))
        diag_rows = list(wb["批次超期核对"].iter_rows(values_only=True))
    finally:
        wb.close()
    assert [r[0] for r in task_rows[1:]] == ["PB1"]
    assert [r[0] for r in diag_rows[1:]] == ["PB-ZERO", "PB1"]
