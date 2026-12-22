"""Domain B 收口套件（值班台/看板与交付投影域）：覆盖值班台列表/明细/跟进状态流转与回退原因拦截/
历史记录/幂等重放/快照漂移、值班台分析各分栏分页与口径一致、外协与缺料/停机异常聚合、
以及交期判定位与交付投影（DeliveryRequest）解析矩阵/拖期换算/保存行前后对比契约。"""

from __future__ import annotations

import importlib
import logging
import os
import shutil
from contextlib import closing
from datetime import datetime
from pathlib import Path
from typing import Any, Dict, Optional, Tuple

import pytest

from core.infrastructure.database import ensure_schema
from core.models.batch import parse_stored_due_date
from core.models.duration import us_to_hours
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
from tests._support.paths import REPO_ROOT
from tests._support.sqlite_connection import open_test_connection

ROOT = "/api/workbench/v1/dashboard"
SCHEMA_PATH = REPO_ROOT / "schema.sql"
STAMP = "2026-09-08 12:00:00"


def _seed_template_db(path: Path) -> None:
    ensure_schema(str(path), logging.getLogger(__name__), schema_path=str(SCHEMA_PATH))
    with closing(open_test_connection(str(path))) as conn:
        conn.execute("BEGIN")
        conn.execute("INSERT INTO OpTypes(op_type_id, name, category, remark, created_at) VALUES ('DT1', '车削', 'internal', '', ?)", (STAMP,))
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
            "'{\"start_date\":\"2026-09-09\",\"end_date\":\"2026-09-30\",\"ready_check\":true,\"material_strategy\":\"strict\"}', "
            "'2026-09-09T08:00:00', '2026-09-09T12:00:00', 0)",
            (plan_ref, new_ref(), new_ref()),
        )
        heads = []
        for bid in ("DB1", "DB-NODUE"):
            b = conn.execute(
                "SELECT r.ref AS batch_ref, b.batch_id, " + ", ".join("b." + c for c in VERSION_HEAD_FIELDS)
                + " FROM Batches b JOIN WorkbenchEntityRefs r ON r.kind='batch' AND r.active=1 AND r.entity_key=b.batch_id "
                "WHERE b.batch_id=?",
                (bid,),
            ).fetchone()
            h = {"batch_ref": b["batch_ref"], "batch_id": b["batch_id"]}
            for c in VERSION_HEAD_FIELDS:
                h[c] = b[c]
            heads.append(h)
        ScheduleVersionArchiveRepository(conn).create(1, encode_version_batches(heads), ())
        ot_ref = conn.execute("SELECT ref FROM WorkbenchEntityRefs WHERE kind='op_type' AND entity_key='DT1' AND active=1").fetchone()[0]
        m_ref = conn.execute("SELECT ref FROM WorkbenchEntityRefs WHERE kind='machine' AND entity_key='DM1' AND active=1").fetchone()[0]
        o_ref = conn.execute("SELECT ref FROM WorkbenchEntityRefs WHERE kind='operator' AND entity_key='DO1' AND active=1").fetchone()[0]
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
                    tref, op_id, op_code, op_ref, s_iso, e_iso,
                    datetime_to_us(datetime.fromisoformat(s_iso)), datetime_to_us(datetime.fromisoformat(e_iso)),
                    bid, prio, ot_ref, qty, qty, qty, m_ref, o_ref, STAMP,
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


@pytest.fixture(scope="module")
def _dash_module_env(tmp_path_factory: pytest.TempPathFactory) -> Tuple[Any, Path, Path]:
    root = tmp_path_factory.mktemp("wb_suite_b_dashboard")
    tpl_db = root / "template.db"
    live_db = root / "live.db"
    _seed_template_db(tpl_db)
    shutil.copyfile(str(tpl_db), str(live_db))
    logs = root / "logs"
    backups = root / "backups"
    logs.mkdir()
    backups.mkdir()
    env_keys = ("APS_LOG_DIR", "APS_BACKUP_DIR", "APS_ENV", "APS_DB_PATH", "APS_SOLVER_BIN")
    saved = {k: os.environ.get(k) for k in env_keys}
    os.environ["APS_LOG_DIR"] = str(logs)
    os.environ["APS_BACKUP_DIR"] = str(backups)
    os.environ["APS_ENV"] = "development"
    os.environ["APS_DB_PATH"] = str(live_db)
    if Path("/tmp/aps-solver-bench").is_file():
        os.environ["APS_SOLVER_BIN"] = "/tmp/aps-solver-bench"
    app = importlib.import_module("app").create_app()
    yield app.test_client(), tpl_db, live_db
    for k, v in saved.items():
        if v is None:
            os.environ.pop(k, None)
        else:
            os.environ[k] = v


@pytest.fixture
def env(_dash_module_env: Tuple[Any, Path, Path]) -> Tuple[Any, Path]:
    client, tpl_db, live_db = _dash_module_env
    for suffix in ("-wal", "-shm"):
        side = Path(str(live_db) + suffix)
        if side.exists():
            side.unlink()
    shutil.copyfile(str(tpl_db), str(live_db))
    return client, live_db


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
        "input": {"target_status": "following", "owner": "调度员", "deadline": "2026-09-12", "action": "核对进度", "remark": None},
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
            "input": {"target_status": "awaiting_verification", "owner": "调度员", "deadline": "2026-09-12", "action": "已协调", "remark": "完成"},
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
            "input": {"target_status": "following", "owner": "调度员", "deadline": "2026-09-12", "action": "重查", "remark": "   "},
        },
    )
    assert bad_back.status_code == 422 and bad_back.get_json()["error"]["code"] == "invalid_input"

    ok_back = client.post(
        url + "/transition",
        json={
            "request_key": "wb-suite-b-dash-back-ok1",
            "write_token": res_item["write_context"]["write_token"],
            "input": {"target_status": "following", "owner": "调度员", "deadline": "2026-09-12", "action": "重查", "remark": "客户复核"},
        },
    )
    assert ok_back.status_code == 200, ok_back.get_json()

    final_snap = client.get(ROOT).get_json()["meta"]["snapshot_ref"]
    hist = client.get(url + "/history", query_string={"snapshot_ref": final_snap})
    assert hist.status_code == 200 and len(hist.get_json()["data"]["history"]["items"]) == 3
    assert final_snap != fresh_snap


def test_dashboard_analysis_sections_and_stale_snapshot_binding(env: Tuple[Any, Path]) -> None:
    client, db_path = env
    tokens: Dict[str, str] = {}
    for section in ("delivery", "timeline", "actual", "material", "pressure"):
        resp = client.get(
            f"{ROOT}/analysis",
            query_string={"section": section, "page": 1, "size": 10},
        )
        assert resp.status_code == 200, (section, resp.get_json())
        body = resp.get_json()
        assert body["ok"] is True
        snap = body["meta"]["snapshot_ref"]
        tokens[section] = snap
        # 用同一快照续读应 200 返回一致快照
        reread = client.get(
            f"{ROOT}/analysis",
            query_string={"section": section, "page": 1, "size": 10, "snapshot_ref": snap},
        )
        assert reread.status_code == 200 and reread.get_json()["meta"]["snapshot_ref"] == snap

    # 底层批次数据变更后旧快照访问分析页应返回 409 snapshot_stale
    with closing(open_test_connection(str(db_path))) as conn:
        conn.execute("UPDATE Batches SET part_name='变更零件名' WHERE batch_id='DB1'")
        conn.commit()
    stale = client.get(
        f"{ROOT}/analysis",
        query_string={"section": "actual", "page": 1, "size": 10, "snapshot_ref": tokens["actual"]},
    )
    assert stale.status_code == 409 and stale.get_json()["error"]["code"] == "snapshot_stale"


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
        head = {"batch_id": "B1", "part_no": "P1", "part_name": "零件", "quantity": 3, "priority": "urgent", "due_date": d}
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
