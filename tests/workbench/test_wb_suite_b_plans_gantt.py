"""Domain B 收口套件（正式计划、甘特、归档与读上下文域）：覆盖正式计划列表/工作台/任务/甘特图/产能/基线/导出、
多版本切换与历史版只读隔离、实际甘特工作台与导出（自制与外协口径）、公开令牌精确查找与快照防篡改契约。"""

from __future__ import annotations

import json
from contextlib import closing
from datetime import datetime
from pathlib import Path
from typing import Any, Dict, List, Tuple

import pytest

from core.shared.local_datetime import datetime_to_us
from core.shared.refs import new_ref
from data.repositories.schedule_version_archive_repo import (
    VERSION_HEAD_FIELDS,
    ScheduleVersionArchiveRepository,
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
            "INSERT INTO Machines(machine_id, name, category, status, remark, team_id, created_at, updated_at) "
            "VALUES ('PM1', '数控车1', 'precision', 'active', '', 'T1', ?, ?)",
            (STAMP, STAMP),
        )
        conn.execute("INSERT INTO MachineOpTypes(machine_id, op_type_id) VALUES ('PM1', 'PT-IN')")
        conn.execute(
            "INSERT INTO Operators(operator_id, name, status, max_concurrent_machines, remark, team_id, created_at, updated_at) "
            "VALUES ('PO1', '周工', 'active', 1, '', 'T1', ?, ?)",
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
    client, _, p1, p2 = env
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

    base = client.get(f"{API}/plans/{p2}/baseline", query_string={"snapshot_ref": snap})
    assert base.status_code == 200 and base.get_json()["ok"] is True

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
                "completed_quantity": 4,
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
    assert ag_exp.status_code == 200 and "PB1" in ag_exp.data.decode("utf-8-sig")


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
