"""Domain B 收口套件（批次管理域）：覆盖批次列表/筛选/排序/全选/Facets/创建/编辑/工序更新与模板同步/
物料与到料日齐套/十进制守恒拆批与撤拆/批量改复制删除/正式计划归属保护与撤出/固定批次/XLSX 模板与导入导出闭环。"""

from __future__ import annotations

import json
import uuid
from contextlib import closing
from datetime import date, datetime, timedelta
from fractions import Fraction
from io import BytesIO
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

import pytest

from core.services.workbench.batch.file_codec import write_batch_file
from core.shared.local_datetime import datetime_to_us
from core.shared.refs import new_ref
from data.repositories.schedule_version_archive_repo import (
    VERSION_HEAD_FIELDS,
    ScheduleVersionArchiveRepository,
    encode_version_batches,
)
from data.repositories.workbench_plan_identity_repo import WorkbenchPlanIdentityRepository
from data.repositories.workbench_template_lineage_repo import WorkbenchTemplateLineageRepository
from tests._support.schema_template import clone_schema_db
from tests._support.sqlite_connection import open_test_connection
from tests.workbench.wb_web_api_support import seeded_db_path as seeded_db_path
from tests.workbench.wb_web_api_support import seeded_env as seeded_env

BASE = "/api/workbench/v1/entities/batch"
STAMP = "2026-09-01 08:00:00"
TODAY = date.today().isoformat()


def _insert_schedule_head_and_row(conn: Any, version: int, op_id: int, start_iso: str, end_iso: str) -> str:
    """用生产真实归档仓储写入一个正式计划版本头与单条排程行。"""
    plan_ref = new_ref()
    task_ref = new_ref()
    conn.execute(
        "INSERT INTO ScheduleHistory (version, plan_ref, schedule_time, adopted_at, batch_count, op_count, "
        "request_key, declared_operator, application_operator, reason, source_kind, source_ref, source_label, "
        "baseline_kind, baseline_captured_at, baseline_captured_task_count, material_policy_json, "
        "plan_start_time, plan_end_time, end_includes_point, receipt_ref) "
        "VALUES (?, ?, ?, ?, 1, 1, ?, '调度员', 'tester', 'seed', 'candidate_adoption', ?, 'seed', "
        "'none', ?, 0, '{\"mode\":\"standard\"}', ?, ?, 0, ?)",
        (
            version,
            plan_ref,
            start_iso,
            STAMP,
            f"seed-ver-{version}",
            new_ref(),
            STAMP,
            start_iso,
            end_iso,
            uuid.uuid4().hex,
        ),
    )
    row = conn.execute(
        "SELECT bo.id, bo.op_code, bo.batch_id, bo.seq, bo.op_type_id, bo.op_type_name, bo.source, "
        "bo.setup_us, bo.unit_us, b.quantity, b.priority, r.ref AS batch_ref, "
        + ", ".join("b." + c for c in VERSION_HEAD_FIELDS)
        + ", op_r.ref AS op_ref, ot_r.ref AS ot_ref, m_r.ref AS m_ref, o_r.ref AS o_ref "
        "FROM BatchOperations bo "
        "JOIN Batches b ON b.batch_id = bo.batch_id "
        "JOIN WorkbenchEntityRefs r ON r.kind = 'batch' AND r.active = 1 AND r.entity_key = b.batch_id "
        "JOIN WorkbenchPlanSourceRefs op_r ON op_r.active = 1 AND op_r.source_key = CAST(bo.id AS TEXT) "
        "JOIN WorkbenchEntityRefs ot_r ON ot_r.kind = 'op_type' AND ot_r.active = 1 AND ot_r.entity_key = bo.op_type_id "
        "JOIN WorkbenchEntityRefs m_r ON m_r.kind = 'machine' AND m_r.active = 1 AND m_r.entity_key = 'M1' "
        "JOIN WorkbenchEntityRefs o_r ON o_r.kind = 'operator' AND o_r.active = 1 AND o_r.entity_key = 'O1' "
        "WHERE bo.id = ?",
        (op_id,),
    ).fetchone()
    head = {"batch_ref": row["batch_ref"], "batch_id": row["batch_id"]}
    for col in VERSION_HEAD_FIELDS:
        head[col] = row[col]
    ScheduleVersionArchiveRepository(conn).create(version, encode_version_batches([head]), ())
    s_us = datetime_to_us(datetime.fromisoformat(start_iso))
    e_us = datetime_to_us(datetime.fromisoformat(end_iso))
    conn.execute(
        "INSERT INTO Schedule (version, task_ref, op_id, op_code, operation_ref, start_time, end_time, "
        "start_us, end_us, is_point_event, batch_id, batch_priority, seq, op_type_name, op_type_ref, "
        "op_type_label, source, setup_us, unit_us, quantity, remaining_quantity, batch_quantity, "
        "quantity_basis, machine_id, machine_ref, machine_label, operator_id, operator_ref, operator_label, "
        "retention_reason, basis_kind, created_at) "
        "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, 0, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'run_admission', "
        "'M1', ?, '数控车1', 'O1', ?, '张工', 'none', 'planned', ?)",
        (
            version,
            task_ref,
            op_id,
            row["op_code"],
            row["op_ref"],
            start_iso,
            end_iso,
            s_us,
            e_us,
            row["batch_id"],
            row["priority"],
            row["seq"],
            row["op_type_name"],
            row["ot_ref"],
            row["op_type_name"],
            row["source"],
            row["setup_us"] or 0,
            row["unit_us"] or 0,
            row["quantity"],
            row["quantity"],
            row["quantity"],
            row["m_ref"],
            row["o_ref"],
            STAMP,
        ),
    )
    return plan_ref


@pytest.fixture(scope="module")
def seeded_db(tmp_path_factory: pytest.TempPathFactory) -> Tuple[Path, Tuple[()]]:
    path = clone_schema_db(tmp_path_factory.mktemp("seed") / "template.db")
    with closing(open_test_connection(str(path))) as conn:
        conn.execute("BEGIN")
        conn.execute(
            "INSERT INTO OpTypes(op_type_id, name, category, remark, created_at) "
            "VALUES ('OT1', '车削', 'internal', '', ?), ('OT2', '热处理', 'external', '', ?)",
            (STAMP, STAMP),
        )
        conn.execute(
            "INSERT INTO Operators(operator_id, name, status, max_concurrent_machines, remark, created_at, updated_at) "
            "VALUES ('O1', '张工', 'active', 1, '', ?, ?)",
            (STAMP, STAMP),
        )
        conn.execute(
            "INSERT INTO Machines(machine_id, name, category, status, remark, created_at, updated_at) "
            "VALUES ('M1', '数控车1', 'precision', 'active', '', ?, ?)",
            (STAMP, STAMP),
        )
        conn.execute("INSERT INTO MachineOpTypes(machine_id, op_type_id) VALUES ('M1', 'OT1')")
        conn.execute(
            "INSERT INTO OperatorMachine(id, operator_id, machine_id, skill_level, is_primary, created_at) "
            "VALUES (11, 'O1', 'M1', 'expert', 'yes', ?)",
            (STAMP,),
        )
        conn.execute(
            "INSERT INTO OperatorSkill(id, operator_id, op_type_id, skill_level, is_primary, created_at) "
            "VALUES (12, 'O1', 'OT1', 'normal', 'yes', ?)",
            (STAMP,),
        )
        conn.execute(
            "INSERT INTO Suppliers(supplier_id, name, default_ext_us, status, remark, created_at) "
            "VALUES ('S1', '协力厂A', 280800000000, 'active', '', ?)",
            (STAMP,),
        )
        conn.execute(
            "INSERT INTO Materials(material_id, name, spec, unit, stock_qty, status, remark, created_at) "
            "VALUES ('MAT1', '45号钢', 'D25', 'kg', 100.0, 'active', '', ?)",
            (STAMP,),
        )
        conn.execute(
            "INSERT INTO Parts(part_no, part_name, route_raw, route_parsed, remark, "
            "route_confirmed_at, source_confirmed_at, hours_confirmed_at, created_at, updated_at) "
            "VALUES ('P1', '传动轴', '车削', 'yes', '', ?, ?, ?, ?, ?)",
            (STAMP, STAMP, STAMP, STAMP, STAMP),
        )
        conn.execute(
            "INSERT INTO PartOperations(id, part_no, seq, op_type_id, op_type_name, source, supplier_id, "
            "ext_us, ext_group_id, setup_us, unit_us, status, source_confirmed_at, hours_confirmed_at, created_at) "
            "VALUES (21, 'P1', 1, 'OT1', '车削', 'internal', NULL, NULL, NULL, 1800000000, 900000000, 'active', ?, ?, ?)",
            (STAMP, STAMP, STAMP),
        )
        conn.execute(
            "INSERT INTO Batches(batch_id, part_no, part_name, quantity, due_date, priority, ready_status, "
            "ready_date, remark, plan_code, pinned, created_at, updated_at) VALUES "
            "('FREE-001', 'P1', '传动轴', 6, '2026-10-20', 'normal', 'no', NULL, 'seed-free', 'PLAN-A', 0, ?, ?), "
            "('INPLAN-001', 'P1', '传动轴', 10, '2026-10-15', 'urgent', 'yes', NULL, 'seed-plan', 'PLAN-B', 0, ?, ?)",
            (STAMP, STAMP, STAMP, STAMP),
        )
        conn.execute(
            "INSERT INTO BatchOperations(id, op_code, batch_id, seq, op_type_id, op_type_name, "
            "source, machine_id, operator_id, supplier_id, setup_us, unit_us, ext_us, created_at) VALUES "
            "(31, 'FREE-001_01', 'FREE-001', 1, 'OT1', '车削', 'internal', 'M1', 'O1', NULL, 1800000000, 900000000, NULL, ?), "
            "(32, 'INPLAN-001_01', 'INPLAN-001', 1, 'OT1', '车削', 'internal', 'M1', 'O1', NULL, 0, 900000000, NULL, ?)",
            (STAMP, STAMP),
        )
        tpl_ref, tpl_rev = conn.execute(
            "SELECT ref, revision FROM WorkbenchEntityRefs WHERE kind='template_operation' AND entity_key='21' AND active=1"
        ).fetchone()
        op_refs = WorkbenchPlanIdentityRepository(conn).operation_refs_by_ids([31, 32])
        lineage = WorkbenchTemplateLineageRepository(conn)
        for op_id in (31, 32):
            lineage.append_origin(op_refs[op_id], tpl_ref, tpl_rev, source_eligible=True)
        _insert_schedule_head_and_row(conn, 7, 32, "2026-10-09T08:00:00", "2026-10-09T10:00:00")
        assert not conn.execute("PRAGMA foreign_key_check").fetchall()
        conn.commit()
    return path, ()


def _ref(db_path: Path, kind: str, key: str) -> str:
    with closing(open_test_connection(str(db_path))) as conn:
        row = conn.execute(
            "SELECT ref FROM WorkbenchEntityRefs WHERE kind=? AND entity_key=? AND active=1",
            (kind, key),
        ).fetchone()
        assert row is not None, (kind, key)
        return str(row[0])


def _get_list(client: Any, **params: Any) -> Dict[str, Any]:
    resp = client.get(BASE, query_string=params)
    assert resp.status_code == 200, resp.get_json()
    return resp.get_json()


def _get_detail(client: Any, ref: str) -> Dict[str, Any]:
    resp = client.get(BASE + "/" + ref)
    assert resp.status_code == 200, resp.get_json()
    return resp.get_json()


def _cmd(payload: Dict[str, Any], key: str) -> Dict[str, Any]:
    rkey = key if len(key) >= 16 else f"wb-suite-b-{key}"
    return {"request_key": rkey, "input": payload}


def _assert_err(resp: Any, code: str, status: Optional[int] = None) -> Dict[str, Any]:
    body = resp.get_json()
    assert body["ok"] is False and body["error"]["code"] == code, (resp.status_code, body)
    if status is not None:
        assert resp.status_code == status, (resp.status_code, body)
    return body


def test_list_query_selection_facets_choices_and_snapshot_guard(env: Tuple[Any, Path]) -> None:
    client, db_path = env
    listed = _get_list(client, query="FREE-001")
    assert listed["data"]["page"]["total"] == 1
    assert listed["data"]["entities"][0]["plan_code"] == "PLAN-A"

    # 三态过滤合法且返回精确批号集合，非法旧枚举被拒绝；列筛选旧值返回空集
    expected_by_state = {
        "pending": {"FREE-001", "INPLAN-001"},
        "processing": set(),
        "completed": set(),
    }
    for state, expected_codes in expected_by_state.items():
        resp = client.post(BASE + "/query", json={"status": state})
        assert resp.status_code == 200
        assert {row["business_code"] for row in resp.get_json()["data"]["entities"]} == expected_codes
    _assert_err(client.post(BASE + "/query", json={"status": "scheduled"}), "invalid_input", 400)
    stale_col = client.post(BASE + "/query", json={"column_filters": {"status": ["scheduled"]}})
    assert stale_col.status_code == 200 and stale_col.get_json()["data"]["entities"] == []

    # A18：常规 8 键 vs focus="gaps" 17 键 source_stamp；全选支持无戳/当前戳 200，源表或跨午夜推进 material_day 返 409
    base_scope = {"sort": "plan_code", "direction": "asc"}
    all_list = client.post(BASE + "/query", json=base_scope).get_json()
    assert set(all_list["meta"]) == {"as_of", "source_stamp"}
    base_stamp = all_list["meta"]["source_stamp"]
    base_day, base_revs = base_stamp.split("|")
    assert len(base_day) == 10 and len(base_revs.split(",")) == 8

    gaps_scope = {"sort": "plan_code", "direction": "asc", "focus": "gaps"}
    gaps_list = client.post(BASE + "/query", json=gaps_scope).get_json()
    gaps_stamp = gaps_list["meta"]["source_stamp"]
    gaps_day, gaps_revs = gaps_stamp.split("|")
    assert gaps_day == base_day and len(gaps_revs.split(",")) == 17

    sel_unstamped = client.post(BASE + "/selection", json={}).get_json()
    assert sel_unstamped["ok"] is True and len(sel_unstamped["data"]["refs"]) == 2
    sel_stamped = client.post(BASE + "/selection", json={**base_scope, "source_stamp": base_stamp}).get_json()
    assert sel_stamped["ok"] is True and len(sel_stamped["data"]["refs"]) == 2
    facet = client.post(BASE + "/facets", json={"scope": base_scope, "field": "plan_code"}).get_json()
    assert facet["ok"] is True and set(facet["data"]["values"]) >= {"PLAN-A", "PLAN-B"}

    # 修改非 8 键静态资源表 Machines：常规 8 键 source_stamp 仍 200，但 focus="gaps" 17 键 source_stamp 返 409 snapshot_stale
    with closing(open_test_connection(str(db_path))) as conn:
        conn.execute("UPDATE Machines SET remark='a18-machine-probe' WHERE machine_id='M1'")
        conn.commit()
    still_ok = client.post(BASE + "/selection", json={**base_scope, "source_stamp": base_stamp})
    assert still_ok.status_code == 200 and len(still_ok.get_json()["data"]["refs"]) == 2
    _assert_err(
        client.post(BASE + "/selection", json={**gaps_scope, "source_stamp": gaps_stamp}),
        "snapshot_stale",
        409,
    )

    # 修改相关 8 键源表 Batches：常规 8 键 source_stamp 返 409 snapshot_stale
    with closing(open_test_connection(str(db_path))) as conn:
        conn.execute("UPDATE Batches SET remark='a18-batch-probe' WHERE batch_id='FREE-001'")
        conn.commit()
    _assert_err(
        client.post(BASE + "/selection", json={**base_scope, "source_stamp": base_stamp}),
        "snapshot_stale",
        409,
    )

    # 跨午夜推进 material_day：刚刷新的 source_stamp 也返 409 snapshot_stale
    from web.runtime_host import install_wall_clock

    fresh_stamp = client.post(BASE + "/query", json=base_scope).get_json()["meta"]["source_stamp"]
    next_midnight = datetime.combine(date.fromisoformat(base_day) + timedelta(days=1), datetime.min.time())
    install_wall_clock(client.application, lambda: next_midnight)
    try:
        _assert_err(
            client.post(BASE + "/selection", json={**base_scope, "source_stamp": fresh_stamp}),
            "snapshot_stale",
            409,
        )
    finally:
        install_wall_clock(client.application, datetime.now)

    # 候选目录（全局与单工序）
    catalog = client.get(BASE + "/choices")
    assert catalog.status_code == 200 and len(catalog.get_json()["data"]["parts"]) >= 1
    free_ref = _ref(db_path, "batch", "FREE-001")
    op_ref = _get_detail(client, free_ref)["data"]["operations"][0]["ref"]
    op_choices = client.get(BASE + "/choices", query_string={"batch_ref": free_ref, "operation_ref": op_ref})
    assert op_choices.status_code == 200 and len(op_choices.get_json()["data"]["machines"]) >= 1
    _assert_err(client.get(BASE + "/choices", query_string={"batch_ref": free_ref}), "invalid_input", 400)


def test_batch_create_update_stale_write_and_input_validation(env: Tuple[Any, Path]) -> None:
    client, db_path = env
    part_ref = _ref(db_path, "part", "P1")
    base_fields = {
        "quantity": 8,
        "due_date": "2026-11-01",
        "priority": "urgent",
        "ready_status": "yes",
        "ready_date": None,
        "remark": "new-batch",
    }

    # 非法批号（首尾空白、超长）被 422 拦截
    for idx, bad_code in enumerate((" BAD ", "\u3000BAD", "B" * 201)):
        resp = client.post(
            BASE + "/create",
            json=_cmd({"business_code": bad_code, "part_ref": part_ref, "fields": base_fields}, f"bad-c-{idx:02d}"),
        )
        _assert_err(resp, "invalid_input", 422)

    # 正常创建自动生成模板工序
    payload = {"business_code": "NEW-001", "part_ref": part_ref, "fields": base_fields}
    created = client.post(BASE + "/create", json=_cmd(payload, "batch-create-0001"))
    assert created.status_code == 200, created.get_json()
    new_ref = created.get_json()["data"]["entity_ref"]

    detail = _get_detail(client, new_ref)["data"]
    assert detail["business_code"] == "NEW-001" and len(detail["operations"]) == 1

    # 并发修改批次后用旧 expected_batch_revision 更新应返回 stale_write 且零脏写
    stale_rev = detail["revision"]
    with closing(open_test_connection(str(db_path))) as conn:
        conn.execute("UPDATE Batches SET remark='concurrent-change' WHERE batch_id='NEW-001'")
        conn.commit()
    stale_resp = client.post(
        BASE + "/" + new_ref + "/update",
        json=_cmd({"expected_batch_revision": stale_rev, "fields": {"remark": "must-reject"}}, "batch-stale-upd-01"),
    )
    _assert_err(stale_resp, "stale_write", 409)
    assert _get_detail(client, new_ref)["data"]["fields"]["remark"] == "concurrent-change"

    # 刷新详情拿到新 revision 后正常更新
    fresh_rev = _get_detail(client, new_ref)["data"]["revision"]
    ok_upd = client.post(
        BASE + "/" + new_ref + "/update",
        json=_cmd(
            {"expected_batch_revision": fresh_rev, "fields": {"quantity": 12, "remark": "updated"}},
            "batch-fresh-upd-01",
        ),
    )
    assert ok_upd.status_code == 200
    assert _get_detail(client, new_ref)["data"]["fields"]["quantity"] == 12


def test_operation_update_and_template_sync_lifecycle(env: Tuple[Any, Path]) -> None:
    client, db_path = env
    free_ref = _ref(db_path, "batch", "FREE-001")
    detail = _get_detail(client, free_ref)
    op_ref = detail["data"]["operations"][0]["ref"]

    # 更新单道工序工时
    upd = client.post(
        BASE + "/" + free_ref + "/operation_update",
        json=_cmd(
            {
                "expected_batch_revision": detail["data"]["revision"],
                "operation_ref": op_ref,
                "fields": {"unit_hours": 1.5},
            },
            "op-upd-0001",
        ),
    )
    assert upd.status_code == 200, upd.get_json()
    assert _get_detail(client, free_ref)["data"]["operations"][0]["unit_hours"] == 1.5

    # 工艺模板同步修改第 1 道工序工时并新增第 2 道工序，使首次 sync-preview 产生真实人工冲突，显式传 keep_batch 确认
    with closing(open_test_connection(str(db_path))) as conn:
        conn.execute("UPDATE PartOperations SET unit_us = 1800000000 WHERE id = 21")
        conn.execute(
            "INSERT INTO PartOperations(id, part_no, seq, op_type_id, op_type_name, source, supplier_id, "
            "ext_us, ext_group_id, setup_us, unit_us, status, source_confirmed_at, hours_confirmed_at, created_at) "
            "VALUES (22, 'P1', 2, 'OT2', '热处理', 'external', 'S1', 86400000000, NULL, NULL, NULL, 'active', ?, ?, ?)",
            (STAMP, STAMP, STAMP),
        )
        conn.commit()
    preview = client.post(
        BASE + "/" + free_ref + "/sync-preview",
        json={"input": {"expected_batch_revision": _get_detail(client, free_ref)["data"]["revision"]}},
    )
    assert preview.status_code == 200, preview.get_json()
    pdata = preview.get_json()["data"]
    # 人工编辑过的第 1 道工序与模板新工时产生真实冲突，必须显式传入 keep_batch 后才允许确认
    assert pdata["can_confirm"] is False
    pending_ops = [item["operation_ref"] for item in pdata["changes"] if item["disposition"] == "pending"]
    assert pending_ops == [op_ref]
    preview = client.post(
        BASE + "/" + free_ref + "/sync-preview",
        json={
            "input": {
                "choices": {op_ref: "keep_batch"},
                "expected_batch_revision": _get_detail(client, free_ref)["data"]["revision"],
            }
        },
    )
    assert preview.status_code == 200, preview.get_json()
    pdata = preview.get_json()["data"]
    assert pdata["can_confirm"] is True
    confirm = client.post(
        BASE + "/" + free_ref + "/sync-confirm",
        json=_cmd({"preview_ref": pdata["preview_ref"]}, "sync-confirm-0001"),
    )
    assert confirm.status_code == 200, confirm.get_json()
    synced_ops = _get_detail(client, free_ref)["data"]["operations"]
    assert len(synced_ops) == 2 and synced_ops[0]["unit_hours"] == 1.5 and synced_ops[1]["source"] == "external"

    # N13-2：用料绑在待删工序上时，完整覆盖缺选/错选/多选与显式 None（开工前）确认同步
    mat1_ref = _ref(db_path, "material", "MAT1")
    op2_ref = synced_ops[1]["ref"]
    assert (
        client.post(
            BASE + "/" + free_ref + "/materials_update",
            json=_cmd(
                {
                    "expected_batch_revision": _get_detail(client, free_ref)["data"]["revision"],
                    "rows": [
                        {
                            "row_key": None,
                            "material_ref": mat1_ref,
                            "required_quantity": 6,
                            "available_quantity": 6,
                            "operation_ref": op2_ref,
                            "arrivals": [],
                        }
                    ],
                    "removed_keys": [],
                },
                "sync-mat-bind-01",
            ),
        ).status_code
        == 200
    )
    req_key = _get_detail(client, free_ref)["data"]["materials"]["requirements"][0]["row_key"]
    with closing(open_test_connection(str(db_path))) as conn:
        conn.execute("UPDATE PartOperations SET status = 'deleted' WHERE id = 22")
        conn.commit()

    keep_choice = {op_ref: "keep_batch"}
    miss = client.post(
        BASE + "/" + free_ref + "/sync-preview",
        json={
            "input": {
                "choices": keep_choice,
                "expected_batch_revision": _get_detail(client, free_ref)["data"]["revision"],
            }
        },
    ).get_json()["data"]
    assert miss["can_confirm"] is False and [p["code"] for p in miss["problems"]] == ["material_choice_missing"]

    bad_target = client.post(
        BASE + "/" + free_ref + "/sync-preview",
        json={
            "input": {
                "choices": keep_choice,
                "materials": {req_key: "f" * 48},
                "expected_batch_revision": _get_detail(client, free_ref)["data"]["revision"],
            }
        },
    ).get_json()["data"]
    assert bad_target["can_confirm"] is False and [p["code"] for p in bad_target["problems"]] == [
        "material_target_invalid"
    ]

    extra_sel = client.post(
        BASE + "/" + free_ref + "/sync-preview",
        json={
            "input": {
                "choices": keep_choice,
                "materials": {req_key: None, "unexpected:key": None},
                "expected_batch_revision": _get_detail(client, free_ref)["data"]["revision"],
            },
        },
    ).get_json()["data"]
    assert extra_sel["can_confirm"] is False and [p["code"] for p in extra_sel["problems"]] == [
        "material_choice_unexpected"
    ]

    ok_move = client.post(
        BASE + "/" + free_ref + "/sync-preview",
        json={
            "input": {
                "choices": keep_choice,
                "materials": {req_key: None},
                "expected_batch_revision": _get_detail(client, free_ref)["data"]["revision"],
            }
        },
    ).get_json()["data"]
    assert ok_move["can_confirm"] is True and ok_move["problems"] == []
    rm_confirm = client.post(
        BASE + "/" + free_ref + "/sync-confirm",
        json=_cmd({"preview_ref": ok_move["preview_ref"]}, "sync-rm-confirm1"),
    )
    assert rm_confirm.status_code == 200, rm_confirm.get_json()
    final_det = _get_detail(client, free_ref)["data"]
    assert len(final_det["operations"]) == 1
    assert final_det["materials"]["requirements"][0]["operation_ref"] is None


@pytest.mark.parametrize(
    "quantity, required, initial, arrival_spec, steps",
    [
        (
            7,
            0.12,
            0.01,
            ((TODAY, 0.05), (TODAY, 0.03), ((date.today() + timedelta(days=2)).isoformat(), 0.03)),
            (("split", "main", 1, "a"), ("unsplit", "a")),
        ),
        (6, 0.7, 0.7, (), (("split", "main", 3, "a"), ("split", "a", 1, "b"), ("unsplit", "b"), ("unsplit", "a"))),
        (
            6,
            0.2,
            0.17,
            (((date.today() + timedelta(days=2)).isoformat(), 0.03),),
            (("split", "main", 3, "a"), ("split", "main", 1, "b"), ("unsplit", "a"), ("unsplit", "b")),
        ),
    ],
    ids=["single-split-with-same-day-multi-arrivals", "nested-cards", "siblings-oldest-first"],
)
def test_split_and_unsplit_conserve_quantity_and_decimal_material_shares(
    env: Tuple[Any, Path],
    quantity: int,
    required: float,
    initial: float,
    arrival_spec: Tuple[Tuple[str, float], ...],
    steps: Tuple[Tuple[Any, ...], ...],
) -> None:
    client, db_path = env
    main_ref = _ref(db_path, "batch", "FREE-001")
    mat_ref = _ref(db_path, "material", "MAT1")

    rev = _get_detail(client, main_ref)["data"]["revision"]
    assert (
        client.post(
            BASE + "/" + main_ref + "/update",
            json=_cmd({"expected_batch_revision": rev, "fields": {"quantity": quantity}}, "sp-qty-0001"),
        ).status_code
        == 200
    )

    arrivals = [{"arrival_date": d, "quantity": q} for d, q in arrival_spec]
    rev = _get_detail(client, main_ref)["data"]["revision"]
    mat_resp = client.post(
        BASE + "/" + main_ref + "/materials_update",
        json=_cmd(
            {
                "expected_batch_revision": rev,
                "removed_keys": [],
                "rows": [
                    {
                        "row_key": None,
                        "material_ref": mat_ref,
                        "required_quantity": required,
                        "available_quantity": initial,
                        "operation_ref": None,
                        "arrivals": arrivals,
                    }
                ],
            },
            "sp-mat-0001",
        ),
    )
    assert mat_resp.status_code == 200, mat_resp.get_json()

    def _exact(val: float, frac: Optional[str]) -> Fraction:
        return Fraction(frac) if frac is not None else Fraction(str(val))

    def _mat_state(ref: str) -> Tuple[Tuple[Fraction, Fraction, Fraction], Dict[str, Fraction]]:
        req_row = _get_detail(client, ref)["data"]["materials"]["requirements"][0]
        by_date: Dict[str, Fraction] = {}
        for arr in req_row["arrivals"]:
            day = arr["arrival_date"]
            by_date[day] = by_date.get(day, Fraction(0)) + _exact(arr["quantity"], arr["quantity_fraction"])
        arr_sum = sum(by_date.values(), Fraction(0))
        return (
            _exact(req_row["required_quantity"], req_row["required_quantity_fraction"]),
            _exact(req_row["available_quantity"], req_row["available_quantity_fraction"]),
            arr_sum,
        ), by_date

    def _merge_dates(left: Dict[str, Fraction], right: Dict[str, Fraction]) -> Dict[str, Fraction]:
        merged = dict(left)
        for day, qty in right.items():
            merged[day] = merged.get(day, Fraction(0)) + qty
        return merged

    def _arrival_sig(items: List[Dict[str, Any]]) -> List[Tuple[str, float, Optional[str]]]:
        return [(a["arrival_date"], a["quantity"], a["quantity_fraction"]) for a in items]

    original, original_dates = _mat_state(main_ref)
    cards: Dict[str, str] = {"main": main_ref}
    for idx, step in enumerate(steps):
        if step[0] == "split":
            _, src_name, split_qty, child_name = step
            src_ref = cards[src_name]
            before_src, before_dates = _mat_state(src_ref)
            prev = client.post(
                BASE + "/" + src_ref + "/split-preview",
                json={
                    "input": {
                        "as_of_date": TODAY,
                        "quantity": split_qty,
                        "expected_batch_revision": _get_detail(client, src_ref)["data"]["revision"],
                    }
                },
            )
            assert prev.status_code == 200, prev.get_json()
            pdata = prev.get_json()["data"]
            assert pdata["can_confirm"] is True
            conf = client.post(
                BASE + "/" + src_ref + "/split-confirm",
                json=_cmd({"preview_ref": pdata["preview_ref"]}, f"split-step-{idx:03d}"),
            )
            assert conf.status_code == 200, conf.get_json()
            child_ref = conf.get_json()["data"]["child_ref"]
            cards[child_name] = child_ref
            src_after, src_dates = _mat_state(src_ref)
            child_after, child_dates = _mat_state(child_ref)
            assert tuple(a + b for a, b in zip(src_after, child_after)) == before_src
            assert _merge_dates(src_dates, child_dates) == before_dates
        else:
            _, card_name = step
            card_ref = cards[card_name]
            prev = client.post(
                BASE + "/" + card_ref + "/unsplit-preview",
                json={"input": {"expected_batch_revision": _get_detail(client, card_ref)["data"]["revision"]}},
            )
            assert prev.status_code == 200, prev.get_json()
            pdata = prev.get_json()["data"]
            assert pdata["can_confirm"] is True
            mat_preview = pdata["materials"][0]
            planned_arrivals = mat_preview["after"]["arrivals"]
            child_arr = mat_preview["child"]["arrivals"] if mat_preview["child"] else []

            def _arrival_ids() -> List[int]:
                with closing(open_test_connection(str(db_path))) as conn:
                    return [r[0] for r in conn.execute("SELECT id FROM BatchMaterialArrivals ORDER BY id").fetchall()]

            before_ids = _arrival_ids()
            conf = client.post(
                BASE + "/" + card_ref + "/unsplit-confirm",
                json=_cmd({"preview_ref": pdata["preview_ref"]}, f"unsplit-step-{idx:03d}"),
            )
            assert conf.status_code == 200, conf.get_json()
            if arrival_spec:
                # 同源切分的分批到料按 (arrival_date, origin_id) 精确归并，预览与落库逐笔对齐；无子批退料不重写父批主键。
                stored_arrivals = _get_detail(client, main_ref)["data"]["materials"]["requirements"][0]["arrivals"]
                assert all(isinstance(a["arrival_key"], str) and len(a["arrival_key"]) == 64 for a in stored_arrivals)
                assert _arrival_sig(planned_arrivals) == _arrival_sig(stored_arrivals)
                if child_arr:
                    today_rows = [a for a in stored_arrivals if a["arrival_date"] == TODAY]
                    assert [a["quantity"] for a in today_rows] == [0.03, 0.05]
                    assert all(a["quantity_fraction"] is None for a in today_rows)
                else:
                    assert before_ids and _arrival_ids() == before_ids

    assert _mat_state(main_ref) == (original, original_dates)
    assert _get_detail(client, main_ref)["data"]["fields"]["quantity"] == quantity


def test_exact_qty_split_lineage_stable_arrivals_and_omission_fidelity(env: Tuple[Any, Path]) -> None:
    """B5：A13 精确分数重输实称与删行重添、A08 改期省略保真与 arrival_key 稳定、R2-#3 首次切分 child_id 谱系
    在手改母批后二次拆合（正反序撤拆）永不误合、以及亚微份额省略保真与撤拆精确还原。"""
    client, db_path = env
    part_ref = _ref(db_path, "part", "P1")
    mat_ref = _ref(db_path, "material", "MAT1")
    tomorrow = (date.today() + timedelta(days=1)).isoformat()
    seq = 0

    def _next_key(tag: str) -> str:
        nonlocal seq
        seq += 1
        return f"b5-exact-{tag}-{seq:04d}"

    def _create_batch(code: str, qty: int) -> str:
        resp = client.post(
            BASE + "/create",
            json=_cmd(
                {
                    "business_code": code,
                    "part_ref": part_ref,
                    "fields": {
                        "quantity": qty,
                        "due_date": "2026-11-20",
                        "priority": "normal",
                        "ready_status": "no",
                        "ready_date": None,
                        "remark": "",
                    },
                },
                _next_key("cr"),
            ),
        )
        assert resp.status_code == 200, resp.get_json()
        return resp.get_json()["data"]["entity_ref"]

    def _save_mat(batch_ref: str, rows: List[Dict[str, Any]]) -> Dict[str, Any]:
        resp = client.post(
            BASE + "/" + batch_ref + "/materials_update",
            json=_cmd(
                {
                    "expected_batch_revision": _get_detail(client, batch_ref)["data"]["revision"],
                    "rows": rows,
                    "removed_keys": [],
                },
                _next_key("mat"),
            ),
        )
        assert resp.status_code == 200, resp.get_json()
        return resp.get_json()

    def _split(batch_ref: str, qty: int) -> str:
        prev = client.post(
            BASE + "/" + batch_ref + "/split-preview",
            json={
                "input": {
                    "as_of_date": TODAY,
                    "quantity": qty,
                    "expected_batch_revision": _get_detail(client, batch_ref)["data"]["revision"],
                }
            },
        )
        assert prev.status_code == 200, prev.get_json()
        pdata = prev.get_json()["data"]
        assert pdata["can_confirm"] is True
        conf = client.post(
            BASE + "/" + batch_ref + "/split-confirm",
            json=_cmd({"preview_ref": pdata["preview_ref"]}, _next_key("sp")),
        )
        assert conf.status_code == 200, conf.get_json()
        return conf.get_json()["data"]["child_ref"]

    def _unsplit(card_ref: str) -> None:
        prev = client.post(
            BASE + "/" + card_ref + "/unsplit-preview",
            json={"input": {"expected_batch_revision": _get_detail(client, card_ref)["data"]["revision"]}},
        )
        assert prev.status_code == 200, prev.get_json()
        pdata = prev.get_json()["data"]
        assert pdata["can_confirm"] is True
        conf = client.post(
            BASE + "/" + card_ref + "/unsplit-confirm",
            json=_cmd({"preview_ref": pdata["preview_ref"]}, _next_key("un")),
        )
        assert conf.status_code == 200, conf.get_json()

    def _db_arrivals(batch_code: str) -> List[Tuple[int, str, int, int, int, Optional[int]]]:
        with closing(open_test_connection(str(db_path))) as conn:
            rows = conn.execute(
                "SELECT a.id, a.arrival_date, a.qty_micro, a.qty_rem, a.qty_den, a.origin_id "
                "FROM BatchMaterialArrivals a JOIN BatchMaterials m ON m.id = a.requirement_id "
                "WHERE m.batch_id = ? ORDER BY a.arrival_date, a.qty_micro, a.id",
                (batch_code,),
            ).fetchall()
        return [tuple(r) for r in rows]

    def _db_mat(batch_code: str) -> Tuple[int, int, int, int, int, int]:
        with closing(open_test_connection(str(db_path))) as conn:
            row = conn.execute(
                "SELECT required_micro, required_rem, required_den, available_micro, available_rem, available_den "
                "FROM BatchMaterials WHERE batch_id = ?",
                (batch_code,),
            ).fetchone()
        assert row is not None
        return tuple(row)

    # 1) A13：1/3 精确份额重输 0.333333 落库平小数并清 origin_id（保原 id）；删行重添同样落平小数且换新 id
    a13_ref = _create_batch("B5-A13", 3)
    _save_mat(
        a13_ref,
        [
            {
                "row_key": None,
                "material_ref": mat_ref,
                "required_quantity": 1,
                "available_quantity": 0,
                "operation_ref": None,
                "arrivals": [{"arrival_date": TODAY, "quantity": 1}],
            }
        ],
    )
    a13_child_ref = _split(a13_ref, 1)
    c_arrs_before = _db_arrivals("B5-A13-1")
    p_arrs_before = _db_arrivals("B5-A13")
    assert len(c_arrs_before) == 1 and len(p_arrs_before) == 1
    c_arr_id = c_arrs_before[0][0]
    assert c_arrs_before[0][2:] == (333333, 1, 3, c_arr_id)
    assert p_arrs_before[0][2:] == (666666, 2, 3, c_arr_id)

    c_req = _get_detail(client, a13_child_ref)["data"]["materials"]["requirements"][0]
    assert c_req["required_quantity"] == 0.333333 and c_req["required_quantity_fraction"] == "1/3"
    assert c_req["arrivals"][0]["quantity"] == 0.333333 and c_req["arrivals"][0]["quantity_fraction"] == "1/3"
    res_a13 = _save_mat(
        a13_child_ref,
        [
            {
                "row_key": c_req["row_key"],
                "material_ref": mat_ref,
                "required_quantity": 0.333333,
                "available_quantity": 0,
                "operation_ref": None,
                "arrivals": [
                    {
                        "arrival_key": c_req["arrivals"][0]["arrival_key"],
                        "arrival_date": TODAY,
                        "quantity": 0.333333,
                    }
                ],
            }
        ],
    )
    assert res_a13["result"] == "committed"
    assert _db_mat("B5-A13-1") == (333333, 0, 1, 0, 0, 1)
    assert _db_arrivals("B5-A13-1") == [(c_arr_id, TODAY, 333333, 0, 1, None)]
    c_req_after = _get_detail(client, a13_child_ref)["data"]["materials"]["requirements"][0]
    assert c_req_after["required_quantity_fraction"] is None and c_req_after["arrivals"][0]["quantity_fraction"] is None

    # A13 删行重添
    p_req = _get_detail(client, a13_ref)["data"]["materials"]["requirements"][0]
    old_p_arr_id = p_arrs_before[0][0]
    _save_mat(
        a13_ref,
        [
            {
                "row_key": p_req["row_key"],
                "material_ref": mat_ref,
                "operation_ref": None,
                "arrivals": [{"arrival_key": None, "arrival_date": TODAY, "quantity": 0.666667}],
            }
        ],
    )
    p_arrs_after = _db_arrivals("B5-A13")
    assert len(p_arrs_after) == 1 and p_arrs_after[0][0] > old_p_arr_id
    assert p_arrs_after[0][2:] == (666667, 0, 1, None)

    # 2) A08：纯改到料日期且省略数量保真 ExactQty、arrival_key 与 origin_id；显式 null 422；未知 arrival_key 409
    a08_ref = _create_batch("B5-A08", 3)
    _save_mat(
        a08_ref,
        [
            {
                "row_key": None,
                "material_ref": mat_ref,
                "required_quantity": 1,
                "available_quantity": 0,
                "operation_ref": None,
                "arrivals": [{"arrival_date": TODAY, "quantity": 1}],
            }
        ],
    )
    a08_child_ref = _split(a08_ref, 1)
    a08_before = _db_arrivals("B5-A08-1")[0]
    a08_req = _get_detail(client, a08_child_ref)["data"]["materials"]["requirements"][0]
    a08_arr_key = a08_req["arrivals"][0]["arrival_key"]
    _save_mat(
        a08_child_ref,
        [
            {
                "row_key": a08_req["row_key"],
                "material_ref": mat_ref,
                "operation_ref": None,
                "arrivals": [{"arrival_key": a08_arr_key, "arrival_date": tomorrow}],
            }
        ],
    )
    assert _db_mat("B5-A08-1") == (333333, 1, 3, 0, 0, 1)
    assert _db_arrivals("B5-A08-1") == [(a08_before[0], tomorrow, 333333, 1, 3, a08_before[0])]
    assert (
        _get_detail(client, a08_child_ref)["data"]["materials"]["requirements"][0]["arrivals"][0]["arrival_key"]
        == a08_arr_key
    )

    # 显式 null 必 422；未知 arrival_key 必 409 stale_write
    a08_rev = _get_detail(client, a08_child_ref)["data"]["revision"]
    _assert_err(
        client.post(
            BASE + "/" + a08_child_ref + "/materials_update",
            json=_cmd(
                {
                    "expected_batch_revision": a08_rev,
                    "rows": [
                        {
                            "row_key": a08_req["row_key"],
                            "material_ref": mat_ref,
                            "required_quantity": None,
                            "operation_ref": None,
                        }
                    ],
                    "removed_keys": [],
                },
                _next_key("null-req"),
            ),
        ),
        "invalid_input",
        422,
    )
    _assert_err(
        client.post(
            BASE + "/" + a08_child_ref + "/materials_update",
            json=_cmd(
                {
                    "expected_batch_revision": a08_rev,
                    "rows": [
                        {
                            "row_key": a08_req["row_key"],
                            "material_ref": mat_ref,
                            "operation_ref": None,
                            "arrivals": [{"arrival_key": a08_arr_key, "arrival_date": tomorrow, "quantity": None}],
                        }
                    ],
                    "removed_keys": [],
                },
                _next_key("null-arr"),
            ),
        ),
        "invalid_input",
        422,
    )
    _assert_err(
        client.post(
            BASE + "/" + a08_child_ref + "/materials_update",
            json=_cmd(
                {
                    "expected_batch_revision": a08_rev,
                    "rows": [
                        {
                            "row_key": a08_req["row_key"],
                            "material_ref": mat_ref,
                            "operation_ref": None,
                            "arrivals": [{"arrival_key": "0" * 64, "arrival_date": tomorrow, "quantity": 1}],
                        }
                    ],
                    "removed_keys": [],
                },
                _next_key("stale-arr"),
            ),
        ),
        "stale_write",
        409,
    )

    # 3) R2-#3：拆→手改母批清 origin_id→再拆→正序与反序撤拆永不误合独立实称
    for code, reverse_order in (("B5-R23-FWD", False), ("B5-R23-REV", True)):
        root_ref = _create_batch(code, 6)
        _save_mat(
            root_ref,
            [
                {
                    "row_key": None,
                    "material_ref": mat_ref,
                    "required_quantity": 6,
                    "available_quantity": 0,
                    "operation_ref": None,
                    "arrivals": [{"arrival_date": TODAY, "quantity": 6}],
                }
            ],
        )
        c1_ref = _split(root_ref, 2)
        c1_origin = _db_arrivals(f"{code}-1")[0][0]
        root_req = _get_detail(client, root_ref)["data"]["materials"]["requirements"][0]
        root_arr_id_before = _db_arrivals(code)[0][0]
        # 人工把母批剩 4 的到料改为实称 3（保原 id、清 origin_id），并把需求调整为 4 以便可拆 1 件
        _save_mat(
            root_ref,
            [
                {
                    "row_key": root_req["row_key"],
                    "material_ref": mat_ref,
                    "required_quantity": 4,
                    "available_quantity": 0,
                    "operation_ref": None,
                    "arrivals": [
                        {
                            "arrival_key": root_req["arrivals"][0]["arrival_key"],
                            "arrival_date": TODAY,
                            "quantity": 3,
                        }
                    ],
                }
            ],
        )
        assert _db_arrivals(code) == [(root_arr_id_before, TODAY, 3_000_000, 0, 1, None)]
        c2_ref = _split(root_ref, 1)
        c2_origin = _db_arrivals(f"{code}-2")[0][0]
        assert c2_origin > c1_origin
        assert _db_arrivals(code) == [(root_arr_id_before, TODAY, 2_000_000, 0, 1, c2_origin)]
        if reverse_order:
            _unsplit(c1_ref)
            _unsplit(c2_ref)
        else:
            _unsplit(c2_ref)
            _unsplit(c1_ref)
        restored = _db_arrivals(code)
        assert [(r[1], r[2], r[3], r[4]) for r in restored] == [
            (TODAY, 2_000_000, 0, 1),
            (TODAY, 3_000_000, 0, 1),
        ]

    # 4) 亚微份额 (0, 3, 10) 未触碰省略保真与撤拆精确还原
    sub_ref = _create_batch("B5-SUBMICRO", 10)
    _save_mat(
        sub_ref,
        [
            {
                "row_key": None,
                "material_ref": mat_ref,
                "required_quantity": 0.000003,
                "available_quantity": 0,
                "operation_ref": None,
                "arrivals": [{"arrival_date": TODAY, "quantity": 0.000003}],
            }
        ],
    )
    sub_child_ref = _split(sub_ref, 1)
    sub_req = _get_detail(client, sub_child_ref)["data"]["materials"]["requirements"][0]
    assert sub_req["required_quantity"] == 0.0 and sub_req["required_quantity_fraction"] == "3/10000000"
    assert sub_req["arrivals"][0]["quantity"] == 0.0 and sub_req["arrivals"][0]["quantity_fraction"] == "3/10000000"
    sub_arr_key = sub_req["arrivals"][0]["arrival_key"]
    # 改期但省略所有亚微数量格，必须 200 成功且三整数精确保真
    _save_mat(
        sub_child_ref,
        [
            {
                "row_key": sub_req["row_key"],
                "material_ref": mat_ref,
                "operation_ref": None,
                "arrivals": [{"arrival_key": sub_arr_key, "arrival_date": tomorrow}],
            }
        ],
    )
    assert _db_mat("B5-SUBMICRO-1") == (0, 3, 10, 0, 0, 1)
    assert _db_arrivals("B5-SUBMICRO-1")[0][1:5] == (tomorrow, 0, 3, 10)
    # 改回原日期并撤拆回母批，验证精确还原 0.000003 且 *_fraction 归 None
    _save_mat(
        sub_child_ref,
        [
            {
                "row_key": sub_req["row_key"],
                "material_ref": mat_ref,
                "operation_ref": None,
                "arrivals": [{"arrival_key": sub_arr_key, "arrival_date": TODAY}],
            }
        ],
    )
    _unsplit(sub_child_ref)
    assert _db_mat("B5-SUBMICRO") == (3, 0, 1, 0, 0, 1)
    assert _db_arrivals("B5-SUBMICRO")[0][1:5] == (TODAY, 3, 0, 1)
    restored_req = _get_detail(client, sub_ref)["data"]["materials"]["requirements"][0]
    assert restored_req["required_quantity"] == 0.000003 and restored_req["required_quantity_fraction"] is None


def test_unsplit_merges_duplicate_parent_origin_preserving_earliest_id(env: Tuple[Any, Path]) -> None:
    """B5-R1-A01：母批存在同 (arrival_date, origin_id) 多行且新退回母行数量更小（排序在最早母行之前）时，
    无论最后撤拆的子卡是否带分日到料，预检与落库均归并为 1 行并保留最小母行 id 与原 arrival_key。"""
    client, db_path = env
    part_ref = _ref(db_path, "part", "P1")
    mat_ref = _ref(db_path, "material", "MAT1")
    yesterday = (date.today() - timedelta(days=1)).isoformat()
    seq = 0

    def _next_key(tag: str) -> str:
        nonlocal seq
        seq += 1
        return f"b5-a01-{tag}-{seq:04d}"

    def _create_batch(code: str, qty: int) -> str:
        resp = client.post(
            BASE + "/create",
            json=_cmd(
                {
                    "business_code": code,
                    "part_ref": part_ref,
                    "fields": {
                        "quantity": qty,
                        "due_date": "2026-11-20",
                        "priority": "normal",
                        "ready_status": "no",
                        "ready_date": None,
                        "remark": "",
                    },
                },
                _next_key("cr"),
            ),
        )
        assert resp.status_code == 200, resp.get_json()
        return resp.get_json()["data"]["entity_ref"]

    def _save_mat(batch_ref: str, rows: List[Dict[str, Any]]) -> None:
        resp = client.post(
            BASE + "/" + batch_ref + "/materials_update",
            json=_cmd(
                {
                    "expected_batch_revision": _get_detail(client, batch_ref)["data"]["revision"],
                    "rows": rows,
                    "removed_keys": [],
                },
                _next_key("mat"),
            ),
        )
        assert resp.status_code == 200, resp.get_json()

    def _split(batch_ref: str, qty: int) -> str:
        prev = client.post(
            BASE + "/" + batch_ref + "/split-preview",
            json={
                "input": {
                    "as_of_date": TODAY,
                    "quantity": qty,
                    "expected_batch_revision": _get_detail(client, batch_ref)["data"]["revision"],
                }
            },
        )
        assert prev.status_code == 200, prev.get_json()
        pdata = prev.get_json()["data"]
        assert pdata["can_confirm"] is True
        conf = client.post(
            BASE + "/" + batch_ref + "/split-confirm",
            json=_cmd({"preview_ref": pdata["preview_ref"]}, _next_key("sp")),
        )
        assert conf.status_code == 200, conf.get_json()
        return conf.get_json()["data"]["child_ref"]

    def _unsplit_with_preview(card_ref: str) -> Dict[str, Any]:
        prev = client.post(
            BASE + "/" + card_ref + "/unsplit-preview",
            json={"input": {"expected_batch_revision": _get_detail(client, card_ref)["data"]["revision"]}},
        )
        assert prev.status_code == 200, prev.get_json()
        pdata = prev.get_json()["data"]
        assert pdata["can_confirm"] is True
        conf = client.post(
            BASE + "/" + card_ref + "/unsplit-confirm",
            json=_cmd({"preview_ref": pdata["preview_ref"]}, _next_key("un")),
        )
        assert conf.status_code == 200, conf.get_json()
        return pdata

    def _db_arrivals(batch_code: str) -> List[Tuple[int, str, int, int, int, Optional[int]]]:
        with closing(open_test_connection(str(db_path))) as conn:
            rows = conn.execute(
                "SELECT a.id, a.arrival_date, a.qty_micro, a.qty_rem, a.qty_den, a.origin_id "
                "FROM BatchMaterialArrivals a JOIN BatchMaterials m ON m.id = a.requirement_id "
                "WHERE m.batch_id = ? ORDER BY a.arrival_date, a.qty_micro, a.id",
                (batch_code,),
            ).fetchall()
        return [tuple(r) for r in rows]

    def _move_arrival_date(batch_ref: str, target_date: str, new_date: str) -> None:
        req = _get_detail(client, batch_ref)["data"]["materials"]["requirements"][0]
        arrivals_payload = [
            {
                "arrival_key": item["arrival_key"],
                "arrival_date": new_date if item["arrival_date"] == target_date else item["arrival_date"],
            }
            for item in req["arrivals"]
        ]
        _save_mat(
            batch_ref,
            [
                {
                    "row_key": req["row_key"],
                    "material_ref": mat_ref,
                    "operation_ref": None,
                    "arrivals": arrivals_payload,
                }
            ],
        )

    # 路径 ①：最后撤拆子卡带分日到料；母批退回的 1 改回 TODAY 后在 (date, qty, id) 排序上位于 id_0 (qty=3) 之前
    p1_code = "B5-A01-WITH-CHILD"
    p1_ref = _create_batch(p1_code, 6)
    _save_mat(
        p1_ref,
        [
            {
                "row_key": None,
                "material_ref": mat_ref,
                "required_quantity": 6,
                "available_quantity": 0,
                "operation_ref": None,
                "arrivals": [{"arrival_date": TODAY, "quantity": 6}],
            }
        ],
    )
    p1_id_0 = _db_arrivals(p1_code)[0][0]
    p1_key_0 = _get_detail(client, p1_ref)["data"]["materials"]["requirements"][0]["arrivals"][0]["arrival_key"]
    p1_card_a = _split(p1_ref, 1)
    p1_origin = _db_arrivals(p1_code)[0][5]
    assert p1_origin is not None
    p1_card_b = _split(p1_ref, 2)
    _move_arrival_date(p1_card_a, TODAY, yesterday)
    _unsplit_with_preview(p1_card_a)
    _move_arrival_date(p1_ref, yesterday, TODAY)
    p1_before = _db_arrivals(p1_code)
    assert len(p1_before) == 2
    assert p1_before[0][0] > p1_id_0 and p1_before[0][1:] == (TODAY, 1_000_000, 0, 1, p1_origin)
    assert p1_before[1] == (p1_id_0, TODAY, 3_000_000, 0, 1, p1_origin)

    p1_preview = _unsplit_with_preview(p1_card_b)
    assert len(p1_preview["materials"][0]["child"]["arrivals"]) == 1
    assert p1_preview["materials"][0]["after"]["arrivals"] == [
        {"arrival_date": TODAY, "quantity": 6.0, "quantity_fraction": None}
    ]
    assert _db_arrivals(p1_code) == [(p1_id_0, TODAY, 6_000_000, 0, 1, p1_origin)]
    p1_detail_arrs = _get_detail(client, p1_ref)["data"]["materials"]["requirements"][0]["arrivals"]
    assert len(p1_detail_arrs) == 1
    assert p1_detail_arrs[0]["arrival_key"] == p1_key_0
    assert p1_detail_arrs[0]["arrival_date"] == TODAY
    assert p1_detail_arrs[0]["quantity"] == 6.0 and p1_detail_arrs[0]["quantity_fraction"] is None

    # 路径 ②：最后撤拆子卡无分日到料（仅消耗初始到料 2），母批同样有 id_new (qty=1) 排在 id_0 (qty=3) 之前
    p2_code = "B5-A01-NO-CHILD"
    p2_ref = _create_batch(p2_code, 6)
    _save_mat(
        p2_ref,
        [
            {
                "row_key": None,
                "material_ref": mat_ref,
                "required_quantity": 6,
                "available_quantity": 2,
                "operation_ref": None,
                "arrivals": [{"arrival_date": TODAY, "quantity": 4}],
            }
        ],
    )
    p2_id_0 = _db_arrivals(p2_code)[0][0]
    p2_key_0 = _get_detail(client, p2_ref)["data"]["materials"]["requirements"][0]["arrivals"][0]["arrival_key"]
    p2_card_a = _split(p2_ref, 2)
    assert _get_detail(client, p2_card_a)["data"]["materials"]["requirements"][0]["arrivals"] == []
    p2_card_b = _split(p2_ref, 1)
    p2_origin = _db_arrivals(p2_code)[0][5]
    assert p2_origin is not None
    _move_arrival_date(p2_card_b, TODAY, yesterday)
    _unsplit_with_preview(p2_card_b)
    _move_arrival_date(p2_ref, yesterday, TODAY)
    p2_before = _db_arrivals(p2_code)
    assert len(p2_before) == 2
    assert p2_before[0][0] > p2_id_0 and p2_before[0][1:] == (TODAY, 1_000_000, 0, 1, p2_origin)
    assert p2_before[1] == (p2_id_0, TODAY, 3_000_000, 0, 1, p2_origin)

    p2_preview = _unsplit_with_preview(p2_card_a)
    assert p2_preview["materials"][0]["child"]["arrivals"] == []
    assert p2_preview["materials"][0]["after"]["arrivals"] == [
        {"arrival_date": TODAY, "quantity": 4.0, "quantity_fraction": None}
    ]
    assert _db_arrivals(p2_code) == [(p2_id_0, TODAY, 4_000_000, 0, 1, p2_origin)]
    p2_detail_arrs = _get_detail(client, p2_ref)["data"]["materials"]["requirements"][0]["arrivals"]
    assert len(p2_detail_arrs) == 1
    assert p2_detail_arrs[0]["arrival_key"] == p2_key_0
    assert p2_detail_arrs[0]["arrival_date"] == TODAY
    assert p2_detail_arrs[0]["quantity"] == 4.0 and p2_detail_arrs[0]["quantity_fraction"] is None


def test_split_boundary_guards_and_bulk_copy_update_delete_atomic(env: Tuple[Any, Path]) -> None:
    client, db_path = env
    free_ref = _ref(db_path, "batch", "FREE-001")

    # 超出母批留 1 件上限被拒绝；合法数量拆批预检返回 maximum_quantity=5 且无料时 startable_quantity=None
    _assert_err(
        client.post(
            BASE + "/" + free_ref + "/split-preview",
            json={
                "input": {
                    "as_of_date": TODAY,
                    "quantity": 6,
                    "expected_batch_revision": _get_detail(client, free_ref)["data"]["revision"],
                }
            },
        ),
        "invalid_input",
        422,
    )
    ok_split = client.post(
        BASE + "/" + free_ref + "/split-preview",
        json={
            "input": {
                "as_of_date": TODAY,
                "quantity": 2,
                "expected_batch_revision": _get_detail(client, free_ref)["data"]["revision"],
            }
        },
    )
    assert ok_split.status_code == 200
    sdata = ok_split.get_json()["data"]
    assert sdata["has_materials"] is False and sdata["startable_quantity"] is None and sdata["maximum_quantity"] == 5

    # 批量改字段、复制（自动避重顺延）与删除
    def _bulk(
        action: str, refs: List[str], patch: Optional[Dict[str, Any]] = None, key: str = "bulk-0001"
    ) -> Dict[str, Any]:
        p = client.post(
            BASE + "/bulk-preview",
            json={"input": {"action": action, "refs": refs, "patch": patch or {}}},
        )
        assert p.status_code == 200, p.get_json()
        pdata = p.get_json()["data"]
        assert pdata["can_confirm"] is True
        c = client.post(BASE + "/bulk-confirm", json=_cmd({"preview_ref": pdata["preview_ref"]}, key))
        assert c.status_code == 200, c.get_json()
        return c.get_json()["data"]

    _bulk("update", [free_ref], {"priority": "urgent", "remark": "bulk-remark"}, key="bulk-upd-0001")
    assert _get_detail(client, free_ref)["data"]["fields"]["remark"] == "bulk-remark"

    copied1 = _bulk("copy", [free_ref], key="bulk-copy-0001")
    new_ref1 = copied1["items"][0]["entity_ref"]
    copied2 = _bulk("copy", [free_ref], key="bulk-copy-0002")
    new_ref2 = copied2["items"][0]["entity_ref"]
    code1 = _get_detail(client, new_ref1)["data"]["business_code"]
    code2 = _get_detail(client, new_ref2)["data"]["business_code"]
    assert code1 != "FREE-001" and code2 != code1

    _bulk("delete", [new_ref1, new_ref2], key="bulk-del-0001")
    _assert_err(client.get(BASE + "/" + new_ref1), "entity_not_found", 404)


def test_plan_membership_protection_withdraw_and_pin_controls(env: Tuple[Any, Path]) -> None:
    client, db_path = env
    inplan_ref = _ref(db_path, "batch", "INPLAN-001")
    free_ref = _ref(db_path, "batch", "FREE-001")
    detail = _get_detail(client, inplan_ref)["data"]
    assert detail["plan_membership"] == {"state": "in_plan", "version": 7}
    assert detail["capabilities"]["batch.withdraw"] is True
    assert detail["capabilities"]["batch.delete"] is False

    # 在计划批次可钉死/取消钉死；不在计划的批次钉死被 409 拒绝
    _assert_err(
        client.post(
            BASE + "/" + free_ref + "/pin", json={"request_key": "wb-suite-b-pin-deny", "input": {"pinned": True}}
        ),
        "constraint_conflict",
        409,
    )
    pin_resp = client.post(
        BASE + "/" + inplan_ref + "/pin",
        json={"request_key": "wb-suite-b-pin-0001", "input": {"pinned": True}},
    )
    assert pin_resp.status_code == 200, pin_resp.get_json()
    actions_resp = client.post(BASE + "/pin-actions", json={"batch_refs": [inplan_ref]})
    assert actions_resp.status_code == 200, actions_resp.get_json()
    item = actions_resp.get_json()["data"]["items"][0]
    assert item["pinned"] is True and item["pin_action"]["allowed"] is True
    unpin_resp = client.post(
        BASE + "/bulk-pin",
        json={"request_key": "wb-suite-b-unpin-0001", "input": {"refs": [inplan_ref], "pinned": False}},
    )
    assert unpin_resp.status_code == 200, unpin_resp.get_json()

    # 在计划批次改数量被结构门拦截，改备注允许
    fresh_rev = _get_detail(client, inplan_ref)["data"]["revision"]
    _assert_err(
        client.post(
            BASE + "/" + inplan_ref + "/update",
            json=_cmd({"expected_batch_revision": fresh_rev, "fields": {"quantity": 12}}, "inplan-qty-reject"),
        ),
        "constraint_conflict",
        409,
    )
    assert (
        client.post(
            BASE + "/" + inplan_ref + "/update",
            json=_cmd({"expected_batch_revision": fresh_rev, "fields": {"remark": "note-ok"}}, "inplan-remark-ok"),
        ).status_code
        == 200
    )

    # 撤出后状态变为 withdrawn，不可重复撤出，且结构门放行允许删除
    w_det = _get_detail(client, inplan_ref)["data"]
    withdraw_payload = {
        "expected_batch_revision": w_det["revision"],
        "expected_plan_version": w_det["plan_membership"]["version"],
        "declared_operator": "调度员",
        "reason": "客户改期",
    }
    w_resp = client.post(
        BASE + "/" + inplan_ref + "/withdraw",
        json=_cmd(withdraw_payload, "withdraw-0001"),
    )
    assert w_resp.status_code == 200 and w_resp.get_json()["data"]["version"] == 7
    after_w = _get_detail(client, inplan_ref)["data"]
    assert after_w["plan_membership"] == {"state": "withdrawn", "version": 7}
    assert after_w["capabilities"]["batch.delete"] is True
    _assert_err(
        client.post(
            BASE + "/" + inplan_ref + "/withdraw",
            json=_cmd({**withdraw_payload, "expected_batch_revision": after_w["revision"]}, "withdraw-0002"),
        ),
        "constraint_conflict",
        409,
    )


def test_batch_xlsx_template_import_issues_and_export_roundtrip(env: Tuple[Any, Path]) -> None:
    client, db_path = env
    # 1) 模板下载
    tpl = client.get(BASE + "/template")
    assert tpl.status_code == 200 and tpl.headers["X-Workbench-Row-Count"] == "0" and len(tpl.data) > 100

    def _import_preview(mode: str, content: bytes, name: str) -> Dict[str, Any]:
        resp = client.post(
            BASE + "/import-preview",
            data={"mode": mode, "file": (BytesIO(content), name)},
            content_type="multipart/form-data",
        )
        assert resp.status_code == 200, resp.get_json()
        return resp.get_json()["data"]

    # 2) 导入预检：含非法行拒绝确认并可下载问题清单 CSV
    bad_xlsx = write_batch_file(
        [
            [" B-PAD ", None, "P1", 5, "2026-10-20", "普通", "齐套", "", "", "未开工", "齐套"],
            ["B-MISS", None, "NO-SUCH-PART", 5, "2026-10-20", "普通", "齐套", "", "", "未开工", "齐套"],
        ]
    )
    bdata = _import_preview("append", bad_xlsx, "bad.xlsx")
    assert bdata["can_confirm"] is False and bdata["capabilities"] == {"batch.import_confirm": False}
    issues_csv = client.get(BASE + "/import-errors", query_string={"preview_ref": bdata["preview_ref"]})
    assert issues_csv.status_code == 200 and "B-MISS" in issues_csv.data.decode("utf-8-sig")

    # 3) 合法文件追加导入（含内部空格批号保真与真实齐套日期）+ 确认落库
    future_day = (date.today() + timedelta(days=10)).isoformat()

    ok_xlsx = write_batch_file(
        [["IMP 001", "PLAN-IMP", "P1", 9, future_day, "普通", "齐套", future_day, "from-xlsx", "未开工", "齐套"]]
    )
    odata = _import_preview("append", ok_xlsx, "ok.xlsx")
    assert odata["can_confirm"] is True, odata["rows"]
    conf = client.post(
        BASE + "/import-confirm",
        json=_cmd({"preview_ref": odata["preview_ref"]}, "batch-imp-0001"),
    )
    assert conf.status_code == 200, conf.get_json()
    imp_ref = _ref(db_path, "batch", "IMP 001")
    assert _get_detail(client, imp_ref)["data"]["fields"]["quantity"] == 9

    # 4) 单步 POST 导出下载（筛选 + 选中）+ M02（9 个可填列禁纯空白、三列“清除”与 \清除往返对称）
    exp_dl = client.post(BASE + "/export", json={"selection": "filtered", "scope": {"query": "IMP 001"}})
    assert (
        exp_dl.status_code == 200
        and exp_dl.headers["X-Workbench-Row-Count"] == "1"
        and exp_dl.headers.get("X-Workbench-As-Of")
        and all("snapshot" not in k.lower() for k in exp_dl.headers.keys())
        and len(exp_dl.data) > 100
    )
    sel_dl = client.post(BASE + "/export", json={"selection": "selected", "scope": {}, "refs": [imp_ref]})
    assert (
        sel_dl.status_code == 200
        and sel_dl.headers["X-Workbench-Row-Count"] == "1"
        and sel_dl.headers.get("X-Workbench-As-Of")
        and all("snapshot" not in k.lower() for k in sel_dl.headers.keys())
    )

    rt_prev = _import_preview("overwrite", exp_dl.data, "roundtrip.xlsx")
    assert rt_prev["can_confirm"] is True and [r["action"] for r in rt_prev["rows"]] == ["unchanged"]

    # 9 个可填列全覆盖纯空白拒收 + 不可清空枚举列拒收“清除”
    import openpyxl

    from core.models.workbench_batch_file import HEADERS as BATCH_HEADERS
    from core.models.workbench_table_descriptor import WHITESPACE_ONLY_CELL_MESSAGE

    base_row = ["IMP 001", None, "P1", 9, future_day, "普通", "齐套", future_day, "ok", "未开工", "齐套"]
    ws_rows = [base_row[:i] + ["   "] + base_row[i + 1 :] for i in range(9)] + [
        ["IMP 001", None, "P1", 9, future_day, "清除", "齐套", future_day, "", "未开工", "齐套"]
    ]
    ws_prev = _import_preview("append", write_batch_file(ws_rows), "ws.xlsx")
    assert ws_prev["can_confirm"] is False
    for idx, label in enumerate(BATCH_HEADERS):
        assert any(label in msg and WHITESPACE_ONLY_CELL_MESSAGE in msg for msg in ws_prev["rows"][idx]["errors"])
    assert any("不能填“清除”" in msg for msg in ws_prev["rows"][9]["errors"])

    # 更新清空三列（due_date/ready_date/remark 均由真值置 None）+ 导出核三处“清除”+ 字面 \清除往返对称
    clr_xlsx = write_batch_file(
        [
            ["IMP 001", None, None, None, "清除", None, None, "清除", "清除", None, None],
            [r"\清除", None, "P1", 3, future_day, "普通", "齐套", future_day, r"\清除", None, None],
        ]
    )
    clr_prev = _import_preview("overwrite", clr_xlsx, "clear.xlsx")
    assert clr_prev["can_confirm"] is True, clr_prev["rows"]
    assert (
        client.post(
            BASE + "/import-confirm",
            json=_cmd({"preview_ref": clr_prev["preview_ref"]}, "batch-m02-clear-01"),
        ).status_code
        == 200
    )
    imp_fields = _get_detail(client, imp_ref)["data"]["fields"]
    assert (imp_fields["due_date"], imp_fields["ready_date"], imp_fields["remark"]) == (None, None, None)
    lit_ref = _ref(db_path, "batch", "清除")
    assert _get_detail(client, lit_ref)["data"]["fields"]["remark"] == "清除"

    # 导出清空后的 IMP 001 直接核 3 处“清除”单元格，并验证字面“清除”导出回导全 unchanged
    def _export_query(q: str) -> bytes:
        dl = client.post(BASE + "/export", json={"selection": "filtered", "scope": {"query": q}})
        assert (
            dl.status_code == 200
            and dl.headers.get("X-Workbench-As-Of")
            and dl.headers.get("X-Workbench-Row-Count") is not None
            and all("snapshot" not in k.lower() for k in dl.headers.keys())
        )
        return dl.data

    wb_clr = openpyxl.load_workbook(BytesIO(_export_query("IMP 001")), data_only=True)
    try:
        ws_clr = wb_clr.worksheets[0]
        hdrs = [c.value for c in ws_clr[1]]
        vals = dict(zip(hdrs, [c.value for c in ws_clr[2]]))
    finally:
        wb_clr.close()
    assert (vals["交期"], vals["齐套日期"], vals["备注"]) == ("清除", "清除", "清除")
    lit_rt = _import_preview("overwrite", _export_query("清除"), "lit_rt.xlsx")
    assert lit_rt["can_confirm"] is True and [r["action"] for r in lit_rt["rows"]] == ["unchanged"]

    # 5) M09：空需求手工标齐套空列表保存保原态；稀疏更新不改写未提交行；删除最后一条物料需求置回 'no'
    m09_ref = _ref(db_path, "batch", "FREE-001")

    def _save_mats(rows: List[Dict[str, Any]], removed: List[str], key: str) -> Dict[str, Any]:
        resp = client.post(
            BASE + "/" + m09_ref + "/materials_update",
            json=_cmd(
                {
                    "expected_batch_revision": _get_detail(client, m09_ref)["data"]["revision"],
                    "rows": rows,
                    "removed_keys": removed,
                },
                key,
            ),
        )
        assert resp.status_code == 200, resp.get_json()
        return resp.get_json()

    assert (
        client.post(
            BASE + "/" + m09_ref + "/update",
            json=_cmd(
                {
                    "expected_batch_revision": _get_detail(client, m09_ref)["data"]["revision"],
                    "fields": {"ready_status": "yes"},
                },
                "m09-mark-yes-001",
            ),
        ).status_code
        == 200
    )
    assert _get_detail(client, m09_ref)["data"]["fields"]["ready_status"] == "yes"
    assert _save_mats([], [], "m09-empty-1")["result"] == "unchanged"
    assert _get_detail(client, m09_ref)["data"]["fields"]["ready_status"] == "yes"

    mat1_ref = _ref(db_path, "material", "MAT1")
    with closing(open_test_connection(str(db_path))) as conn:
        conn.execute(
            "INSERT INTO Materials(material_id, name, spec, unit, stock_qty, status, remark, created_at) "
            "VALUES ('MAT2', '铜棒', 'Φ20', 'kg', 100, 'active', '', ?)",
            (STAMP,),
        )
        conn.commit()
    mat2_ref = _ref(db_path, "material", "MAT2")
    future_arrival = (date.today() + timedelta(days=2)).isoformat()
    _save_mats(
        [
            {
                "row_key": None,
                "material_ref": mat1_ref,
                "required_quantity": 10,
                "available_quantity": 0,
                "operation_ref": None,
                "arrivals": [{"arrival_date": future_arrival, "quantity": 10}],
            },
            {
                "row_key": None,
                "material_ref": mat2_ref,
                "required_quantity": 5,
                "available_quantity": 5,
                "operation_ref": None,
                "arrivals": [],
            },
        ],
        [],
        "m09-add-two",
    )
    before_qty = _get_detail(client, m09_ref)["data"]
    by_code = {r["business_code"]: r for r in before_qty["materials"]["requirements"]}
    # 通过真实批次改量触发 MAT1 进入待复核（reviewed_batch_quantity=NULL, quantity_review_required=1）
    assert (
        client.post(
            BASE + "/" + m09_ref + "/update",
            json=_cmd(
                {
                    "expected_batch_revision": before_qty["revision"],
                    "fields": {"quantity": before_qty["fields"]["quantity"] + 1},
                },
                "m09-change-qty",
            ),
        ).status_code
        == 200
    )
    # 工厂时钟推进到到料日再稀疏更新 MAT2，未提交行 MAT1 仍保原落库核对字段；先删 MAT1 使整批真变 yes，再删末项 MAT2 验 yes -> no
    from web.runtime_host import install_wall_clock

    arrival_dt = datetime.combine(date.today() + timedelta(days=2), datetime.min.time())
    install_wall_clock(client.application, lambda: arrival_dt)
    _save_mats(
        [
            {
                "row_key": by_code["MAT2"]["row_key"],
                "material_ref": mat2_ref,
                "required_quantity": 6,
                "available_quantity": 6,
                "operation_ref": None,
            }
        ],
        [],
        "m09-sparse-upd",
    )
    with closing(open_test_connection(str(db_path))) as conn:
        mat1_stored = conn.execute(
            "SELECT ready_status, reviewed_batch_quantity, quantity_review_required FROM BatchMaterials "
            "WHERE batch_id='FREE-001' AND material_id='MAT1'"
        ).fetchone()
    assert tuple(mat1_stored) == ("no", None, 1)

    _save_mats([], [by_code["MAT1"]["row_key"]], "m09-del-mat1")
    assert _get_detail(client, m09_ref)["data"]["fields"]["ready_status"] == "yes"
    _save_mats([], [by_code["MAT2"]["row_key"]], "m09-del-last")
    assert _get_detail(client, m09_ref)["data"]["fields"]["ready_status"] == "no"


def test_batch_desc_nulls_last_and_numeric_quantity_facets(env: Tuple[Any, Path]) -> None:
    """W5B：交期降序 SQL 与 Python 路径均 NULLS LAST 且同值按批号升序；数量分面按原生数值升序（2 < 10 < 100）。"""
    client, db_path = env
    with closing(open_test_connection(str(db_path))) as conn:
        conn.execute("BEGIN")
        conn.executemany(
            "INSERT INTO Batches(batch_id, part_no, part_name, quantity, due_date, priority, ready_status, "
            "remark, pinned, created_at, updated_at) VALUES (?, 'P1', '轴类', ?, ?, 'normal', 'no', '', 0, ?, ?)",
            [
                ("S-NULL", 10, None, STAMP, STAMP),
                ("S-TIE-A", 2, "2026-06-01", STAMP, STAMP),
                ("S-TIE-B", 100, "2026-06-01", STAMP, STAMP),
                ("S-MAX", 3, "9999-12-31", STAMP, STAMP),
            ],
        )
        conn.commit()

    # 1) SQL 路径（无齐套筛选）
    sql_resp = client.post(BASE + "/query", json={"query": "S-", "sort": "due_date", "direction": "desc", "size": 20})
    assert sql_resp.status_code == 200, sql_resp.get_json()
    sql_codes = [row["business_code"] for row in sql_resp.get_json()["data"]["entities"]]
    assert sql_codes == ["S-MAX", "S-TIE-A", "S-TIE-B", "S-NULL"]

    # 2) Python 路径（带 focus=unready 触发 _sort_candidates）
    py_resp = client.post(
        BASE + "/query",
        json={"query": "S-", "focus": "unready", "sort": "due_date", "direction": "desc", "size": 20},
    )
    assert py_resp.status_code == 200, py_resp.get_json()
    py_codes = [row["business_code"] for row in py_resp.get_json()["data"]["entities"]]
    assert py_codes == ["S-MAX", "S-TIE-A", "S-TIE-B", "S-NULL"]

    # 3) 数量分面保持原生数值升序
    base_scope = {"query": "S-", "sort": "due_date", "direction": "desc", "size": 20}
    facets = client.post(
        BASE + "/facets",
        json={"scope": dict(base_scope), "field": "quantity"},
    )
    assert facets.status_code == 200, facets.get_json()
    assert facets.get_json()["data"]["values"] == [2, 3, 10, 100]


def test_b2b_split_sequence_ready_date_copy_review_and_bulk_narrow_reads(env: Tuple[Any, Path]) -> None:
    """B2B：M05 拆批预检输出用料工序 sequence；M06 拆批保留源批 ready_date；M08 复制预览与落库继承复核态；
    M07 物料窄读维护与停用拦截；B01 子卡详情父批报工门直查台账读模型；K04/K05/K12/K15/K16 回归。"""
    client, db_path = env
    part_ref = _ref(db_path, "part", "P1")
    mat1_ref = _ref(db_path, "material", "MAT1")
    with closing(open_test_connection(str(db_path))) as conn:
        conn.execute("BEGIN")
        conn.execute(
            "INSERT INTO PartOperations(id, part_no, seq, op_type_id, op_type_name, source, supplier_id, "
            "ext_us, ext_group_id, setup_us, unit_us, status, source_confirmed_at, hours_confirmed_at, created_at) "
            "VALUES (22, 'P1', 2, 'OT1', '车削', 'internal', NULL, NULL, NULL, 900000000, 600000000, 'active', ?, ?, ?)",
            (STAMP, STAMP, STAMP),
        )
        conn.execute(
            "INSERT INTO Materials(material_id, name, spec, unit, stock_qty, status, remark, created_at) VALUES "
            "('MAT2', '铜棒', 'D20', 'kg', 50.0, 'active', '', ?), "
            "('MAT-OFF', '停用料', 'D10', 'kg', 0.0, 'inactive', '', ?)",
            (STAMP, STAMP),
        )
        conn.execute(
            "INSERT INTO Parts(part_no, part_name, route_raw, route_parsed, remark, created_at, updated_at) "
            "VALUES ('P-UNREADY', '未齐零件', '', 'no', '', ?, ?)",
            (STAMP, STAMP),
        )
        conn.execute(
            "INSERT INTO Batches(batch_id, part_no, part_name, quantity, due_date, priority, ready_status, "
            "remark, pinned, created_at, updated_at) VALUES "
            "('GEN-OK', 'P1', '传动轴', 5, '2026-09-20', 'normal', 'no', '', 0, ?, ?), "
            "('GEN-WAIT', 'P-UNREADY', '未齐零件', 5, '2026-09-20', 'normal', 'no', '', 0, ?, ?)",
            (STAMP, STAMP, STAMP, STAMP),
        )
        conn.commit()
    mat2_ref = _ref(db_path, "material", "MAT2")
    mat_off_ref = _ref(db_path, "material", "MAT-OFF")

    # 1) 创建带 2 道工序的批次（K12：工艺已齐零件详情 diagnostics == []）
    create_resp = client.post(
        BASE + "/create",
        json=_cmd(
            {
                "business_code": "B2B-SPLIT",
                "part_ref": part_ref,
                "fields": {
                    "quantity": 10,
                    "due_date": "2026-09-25",
                    "priority": "normal",
                    "ready_status": "no",
                    "ready_date": "2025-06-01",
                    "remark": "",
                },
            },
            "b2b-create-split",
        ),
    )
    assert create_resp.status_code == 200, create_resp.get_json()
    split_ref = create_resp.get_json()["data"]["entity_ref"]
    split_det = _get_detail(client, split_ref)
    assert split_det["data"]["template"]["ready"] is True
    assert split_det["data"]["template"]["diagnostics"] == []
    ops = sorted(split_det["data"]["operations"], key=lambda o: o["sequence"])
    assert [o["sequence"] for o in ops] == [1, 2]

    # 2) M07：materials_update 窄读支持新增（开工前 + 第 2 序 + 分日到料）且拦截停用物料
    off_resp = client.post(
        BASE + "/" + split_ref + "/materials_update",
        json=_cmd(
            {
                "expected_batch_revision": split_det["data"]["revision"],
                "rows": [
                    {
                        "row_key": None,
                        "material_ref": mat_off_ref,
                        "required_quantity": 2,
                        "available_quantity": 0,
                        "operation_ref": None,
                        "arrivals": [],
                    }
                ],
                "removed_keys": [],
            },
            "b2b-mat-off",
        ),
    )
    assert off_resp.status_code == 409
    mat_resp = client.post(
        BASE + "/" + split_ref + "/materials_update",
        json=_cmd(
            {
                "expected_batch_revision": _get_detail(client, split_ref)["data"]["revision"],
                "rows": [
                    {
                        "row_key": None,
                        "material_ref": mat1_ref,
                        "required_quantity": 10,
                        "available_quantity": 4,
                        "operation_ref": None,
                        "arrivals": [{"arrival_date": "2026-09-02", "quantity": 6}],
                    },
                    {
                        "row_key": None,
                        "material_ref": mat2_ref,
                        "required_quantity": 10,
                        "available_quantity": 10,
                        "operation_ref": ops[1]["ref"],
                        "arrivals": [],
                    },
                ],
                "removed_keys": [],
            },
            "b2b-mat-add",
        ),
    )
    assert mat_resp.status_code == 200, mat_resp.get_json()

    # 3) M05 + M06：拆批预检输出 sequence（开工前 None / 第 2 序 2）；确认拆批后子卡保留源批 ready_date='2025-06-01'
    sp_prev = client.post(
        BASE + "/" + split_ref + "/split-preview",
        json={
            "input": {
                "as_of_date": "2026-09-10",
                "quantity": 4,
                "expected_batch_revision": _get_detail(client, split_ref)["data"]["revision"],
            },
        },
    )
    assert sp_prev.status_code == 200, sp_prev.get_json()
    sp_data = sp_prev.get_json()["data"]
    assert {m["business_code"]: m["sequence"] for m in sp_data["materials"]} == {"MAT1": None, "MAT2": 2}

    sp_ok = client.post(
        BASE + "/" + split_ref + "/split-confirm",
        json=_cmd({"preview_ref": sp_data["preview_ref"]}, "b2b-split-confirm"),
    )
    assert sp_ok.status_code == 200, sp_ok.get_json()
    child_ref = sp_ok.get_json()["data"]["child_ref"]
    child_det = _get_detail(client, child_ref)["data"]
    assert child_det["fields"]["ready_date"] == "2025-06-01"
    assert child_det["capabilities"]["batch.unsplit_confirm"] is True

    # 4) B01：真链路核验子卡详情父批撤拆门禁（拆出 2 件→排入正式计划被计划门拒→父批真实报工切至现场报工门
    #    并核验父批计划占用与撤出受阻→真实预检并撤销报工切回计划门→正规撤出父批→子卡撤拆 200 成功）
    b01_parent_ref = _ref(db_path, "batch", "FREE-001")
    b01_sp_prev = client.post(
        BASE + "/" + b01_parent_ref + "/split-preview",
        json={
            "input": {
                "as_of_date": TODAY,
                "quantity": 2,
                "expected_batch_revision": _get_detail(client, b01_parent_ref)["data"]["revision"],
            }
        },
    )
    assert b01_sp_prev.status_code == 200, b01_sp_prev.get_json()
    b01_sp_data = b01_sp_prev.get_json()["data"]
    assert b01_sp_data["can_confirm"] is True
    b01_sp_ok = client.post(
        BASE + "/" + b01_parent_ref + "/split-confirm",
        json=_cmd({"preview_ref": b01_sp_data["preview_ref"]}, "b2b-b01-split-2"),
    )
    assert b01_sp_ok.status_code == 200, b01_sp_ok.get_json()
    b01_child_ref = b01_sp_ok.get_json()["data"]["child_ref"]

    # 4a) 拆出后尚未排入计划、无报工：允许撤拆
    b01_child_free = _get_detail(client, b01_child_ref)["data"]
    assert b01_child_free["capabilities"]["batch.unsplit_confirm"] is True
    assert not any(r["action"] == "batch.unsplit_confirm" for r in b01_child_free["blocked_reasons"])

    # 4b) 将父批 FREE-001 排入当前正式计划（版本 8）：子卡撤拆因父批在当前正式计划被拒
    report_day = (date.today() - timedelta(days=2)).isoformat()
    with closing(open_test_connection(str(db_path))) as conn:
        b01_plan_ref = _insert_schedule_head_and_row(conn, 8, 31, f"{report_day}T08:00:00", f"{report_day}T10:00:00")
        b01_task_ref = str(conn.execute("SELECT task_ref FROM Schedule WHERE version = 8 AND op_id = 31").fetchone()[0])
        conn.commit()
    b01_in_plan_det = _get_detail(client, b01_child_ref)["data"]
    assert b01_in_plan_det["capabilities"]["batch.unsplit_confirm"] is False
    in_plan_reasons = [r for r in b01_in_plan_det["blocked_reasons"] if r["action"] == "batch.unsplit_confirm"]
    assert len(in_plan_reasons) == 1
    assert "原批“FREE-001”：" in in_plan_reasons[0]["message"]
    assert "当前正式计划" in in_plan_reasons[0]["message"] and "现场报工" not in in_plan_reasons[0]["message"]
    in_plan_unsplit_err = _assert_err(
        client.post(
            BASE + "/" + b01_child_ref + "/unsplit-preview",
            json={"input": {"expected_batch_revision": _get_detail(client, b01_child_ref)["data"]["revision"]}},
        ),
        "constraint_conflict",
        409,
    )
    assert "原批“FREE-001”：" in in_plan_unsplit_err["error"]["message"]
    assert "当前正式计划" in in_plan_unsplit_err["error"]["message"]

    # 4c) 对父批真实提交 1 笔现场报工：子卡父批撤拆门禁立即识别已有现场报工，且父批同时保持计划占用并禁止撤出
    exec_base = "/api/workbench/v1/execution"
    m1_ref = _ref(db_path, "machine", "M1")
    o1_ref = _ref(db_path, "operator", "O1")
    b01_task0 = client.post(f"{exec_base}/tasks/{b01_task_ref}", json={"plan_ref": b01_plan_ref})
    assert b01_task0.status_code == 200, b01_task0.get_json()
    b01_task0_data = b01_task0.get_json()["data"]["task"]
    b01_ex = b01_task0_data["execution"]
    b01_pause = b01_ex.get("open_pause")
    b01_rep = client.post(
        f"{exec_base}/tasks/{b01_task_ref}/reports",
        json={
            "request_key": "b2b-b01-report-create-01",
            "input": {
                "expected_summary": {
                    "task_ref": b01_task_ref,
                    "execution_state": b01_ex["execution_state"],
                    "active_report_count": len(b01_ex["reports"]),
                    "known_completed_quantity": b01_ex["known_completed_quantity"],
                    "unknown_quantity_count": b01_ex["unknown_record_count"],
                    "open_pause_ref": None if b01_pause is None else b01_pause["pause_ref"],
                },
                "actual_start": f"{report_day}T08:00:00",
                "actual_end": f"{report_day}T09:00:00",
                "completed_quantity": 1,
                "effective_processing_hours": 1.0,
                "actual_machine_ref": m1_ref,
                "actual_operator_ref": o1_ref,
                "remark": "B01真链路报工",
            },
        },
    )
    assert b01_rep.status_code == 200, b01_rep.get_json()

    b01_parent_after_rep = _get_detail(client, b01_parent_ref)["data"]
    assert b01_parent_after_rep["plan_membership"] == {"state": "in_plan", "version": 8}
    assert b01_parent_after_rep["capabilities"]["batch.withdraw"] is False
    parent_withdraw_reasons = [r for r in b01_parent_after_rep["blocked_reasons"] if r["action"] == "batch.withdraw"]
    assert len(parent_withdraw_reasons) == 1 and "现场报工" in parent_withdraw_reasons[0]["message"]

    b01_reported_det = _get_detail(client, b01_child_ref)["data"]
    assert b01_reported_det["capabilities"]["batch.unsplit_confirm"] is False
    report_reasons = [r for r in b01_reported_det["blocked_reasons"] if r["action"] == "batch.unsplit_confirm"]
    assert len(report_reasons) == 1
    assert "原批“FREE-001”：" in report_reasons[0]["message"] and "现场报工" in report_reasons[0]["message"]
    report_unsplit_err = _assert_err(
        client.post(
            BASE + "/" + b01_child_ref + "/unsplit-preview",
            json={"input": {"expected_batch_revision": _get_detail(client, b01_child_ref)["data"]["revision"]}},
        ),
        "constraint_conflict",
        409,
    )
    assert "原批“FREE-001”：" in report_unsplit_err["error"]["message"]
    assert "现场报工" in report_unsplit_err["error"]["message"]

    # 4d) 真实预检并撤销该笔报工：子卡父批撤拆门禁精准回退为“当前正式计划”，父批恢复可撤出
    b01_task1 = client.post(f"{exec_base}/tasks/{b01_task_ref}", json={"plan_ref": b01_plan_ref})
    assert b01_task1.status_code == 200, b01_task1.get_json()
    b01_rep_rec = b01_task1.get_json()["data"]["task"]["execution"]["reports"][0]
    b01_void_input = {
        "original_revision_ref": b01_rep_rec["revision_ref"],
        "reason": "B01真链路撤销",
        "declared_operator": "调度员",
    }
    b01_void_prev = client.post(
        f"{exec_base}/reports/{b01_rep_rec['report_ref']}/void-preview",
        json={"input": b01_void_input},
    )
    assert b01_void_prev.status_code == 200, b01_void_prev.get_json()
    b01_void_prev_data = b01_void_prev.get_json()["data"]
    assert b01_void_prev_data["can_confirm"] is True
    b01_void_ok = client.post(
        f"{exec_base}/reports/{b01_rep_rec['report_ref']}/void",
        json={
            "request_key": "b2b-b01-report-void-0001",
            "input": {"preview_ref": b01_void_prev_data["preview_ref"]},
        },
    )
    assert b01_void_ok.status_code == 200, b01_void_ok.get_json()

    b01_after_void = _get_detail(client, b01_child_ref)["data"]
    assert b01_after_void["capabilities"]["batch.unsplit_confirm"] is False
    after_void_reasons = [r for r in b01_after_void["blocked_reasons"] if r["action"] == "batch.unsplit_confirm"]
    assert len(after_void_reasons) == 1
    assert "当前正式计划" in after_void_reasons[0]["message"] and "现场报工" not in after_void_reasons[0]["message"]

    # 4e) 正规撤出父批 FREE-001 后，子卡恢复允许撤拆并执行撤拆 200 成功
    b01_parent_after_void = _get_detail(client, b01_parent_ref)["data"]
    assert b01_parent_after_void["capabilities"]["batch.withdraw"] is True
    b01_withdraw = client.post(
        BASE + "/" + b01_parent_ref + "/withdraw",
        json=_cmd(
            {
                "expected_batch_revision": b01_parent_after_void["revision"],
                "expected_plan_version": b01_parent_after_void["plan_membership"]["version"],
                "declared_operator": "调度员",
                "reason": "B01撤出计划",
            },
            "b2b-b01-withdraw-01",
        ),
    )
    assert b01_withdraw.status_code == 200, b01_withdraw.get_json()

    b01_child_ready = _get_detail(client, b01_child_ref)
    assert b01_child_ready["data"]["capabilities"]["batch.unsplit_confirm"] is True
    assert not any(r["action"] == "batch.unsplit_confirm" for r in b01_child_ready["data"]["blocked_reasons"])
    b01_unsp_prev = client.post(
        BASE + "/" + b01_child_ref + "/unsplit-preview",
        json={"input": {"expected_batch_revision": _get_detail(client, b01_child_ref)["data"]["revision"]}},
    )
    assert b01_unsp_prev.status_code == 200, b01_unsp_prev.get_json()
    b01_unsp_data = b01_unsp_prev.get_json()["data"]
    assert b01_unsp_data["can_confirm"] is True
    b01_unsp_ok = client.post(
        BASE + "/" + b01_child_ref + "/unsplit-confirm",
        json=_cmd({"preview_ref": b01_unsp_data["preview_ref"]}, "b2b-b01-unsplit-01"),
    )
    assert b01_unsp_ok.status_code == 200, b01_unsp_ok.get_json()
    assert _get_detail(client, b01_parent_ref)["data"]["fields"]["quantity"] == 6
    _assert_err(client.get(BASE + "/" + b01_child_ref), "entity_not_found", 404)

    # 5) M08 + K05：批量复制同时覆盖“已核对 (6, 0)”与“改量待复核 (None, 1)”两批，预览与落库均精确继承
    # 先新建第二批 B2B-REVIEW 并改量进入待复核态
    c2 = client.post(
        BASE + "/create",
        json=_cmd(
            {
                "business_code": "B2B-REVIEW",
                "part_ref": part_ref,
                "fields": {
                    "quantity": 8,
                    "due_date": "2026-09-25",
                    "priority": "normal",
                    "ready_status": "no",
                    "ready_date": None,
                    "remark": "",
                },
            },
            "b2b-create-review",
        ),
    )
    assert c2.status_code == 200
    review_ref = c2.get_json()["data"]["entity_ref"]
    rev_ops = sorted(_get_detail(client, review_ref)["data"]["operations"], key=lambda o: o["sequence"])
    assert (
        client.post(
            BASE + "/" + review_ref + "/materials_update",
            json=_cmd(
                {
                    "expected_batch_revision": _get_detail(client, review_ref)["data"]["revision"],
                    "rows": [
                        {
                            "row_key": None,
                            "material_ref": mat1_ref,
                            "required_quantity": 8,
                            "available_quantity": 8,
                            "operation_ref": rev_ops[1]["ref"],
                            "arrivals": [],
                        }
                    ],
                    "removed_keys": [],
                },
                "b2b-review-mat",
            ),
        ).status_code
        == 200
    )
    assert (
        client.post(
            BASE + "/" + review_ref + "/update",
            json=_cmd(
                {
                    "expected_batch_revision": _get_detail(client, review_ref)["data"]["revision"],
                    "fields": {"quantity": 9},
                },
                "b2b-review-qty",
            ),
        ).status_code
        == 200
    )

    cp_prev = client.post(
        BASE + "/bulk-preview",
        json={"input": {"action": "copy", "refs": [split_ref, review_ref], "patch": {}}},
    )
    assert cp_prev.status_code == 200, cp_prev.get_json()
    cp_data = cp_prev.get_json()["data"]
    after_by_src = {row["entity_ref"]: row["after"] for row in cp_data["rows"]}
    assert after_by_src[review_ref]["display_ready_status"] is None
    assert after_by_src[split_ref]["display_ready_status"] == "no"

    cp_ok = client.post(
        BASE + "/bulk-confirm",
        json=_cmd({"preview_ref": cp_data["preview_ref"]}, "b2b-copy-two"),
    )
    assert cp_ok.status_code == 200, cp_ok.get_json()
    copied_by_src = {item["source_ref"]: item for item in cp_ok.get_json()["data"]["items"]}
    copied_rev_det = _get_detail(client, copied_by_src[review_ref]["entity_ref"])["data"]
    assert copied_rev_det["display_ready_status"] is None
    assert copied_rev_det["materials"]["requirements"][0]["review_required"] is True
    with closing(open_test_connection(str(db_path))) as conn:
        rev_row = conn.execute(
            "SELECT reviewed_batch_quantity, quantity_review_required FROM BatchMaterials WHERE batch_id = ?",
            (copied_by_src[review_ref]["business_code"],),
        ).fetchone()
        split_rows = conn.execute(
            "SELECT reviewed_batch_quantity, quantity_review_required FROM BatchMaterials WHERE batch_id = ?",
            (copied_by_src[split_ref]["business_code"],),
        ).fetchall()
    assert tuple(rev_row) == (None, 1)
    assert all(tuple(r) == (6, 0) for r in split_rows) and len(split_rows) == 2

    # 6) K04：batch_generate 窄读三组分类（generate / has_operations / template_incomplete）与确认生成
    gen_ok_ref = _ref(db_path, "batch", "GEN-OK")
    gen_wait_ref = _ref(db_path, "batch", "GEN-WAIT")
    gp = client.post(
        BASE + "/bulk-preview",
        json={"input": {"action": "generate_operations", "refs": [gen_ok_ref, split_ref, gen_wait_ref], "patch": {}}},
    )
    assert gp.status_code == 200, gp.get_json()
    gp_data = gp.get_json()["data"]
    assert gp_data["groups"] == {"generate": 1, "has_operations": 1, "template_incomplete": 1}
    assert gp_data["can_confirm"] is True
    gc = client.post(
        BASE + "/bulk-confirm",
        json=_cmd({"preview_ref": gp_data["preview_ref"]}, "b2b-gen-confirm"),
    )
    assert gc.status_code == 200, gc.get_json()
    assert gc.get_json()["data"]["items"][0]["operation_count"] == 2

    # 7) K15 + K16：资料总览 entities / issues / detail 一致性
    ov_ent = client.get(
        "/api/workbench/v1/master-overview",
        query_string={"scope": json.dumps({"view": "entities", "size": 50})},
    )
    assert ov_ent.status_code == 200, ov_ent.get_json()
    ov_iss = client.get(
        "/api/workbench/v1/master-overview",
        query_string={"scope": json.dumps({"view": "issues", "size": 50})},
    )
    assert ov_iss.status_code == 200, ov_iss.get_json()
    iss_payload = ov_iss.get_json()
    assert iss_payload["data"]["page"]["total"] == ov_ent.get_json()["data"]["overview"]["stats"]["issues"]
    assert iss_payload["data"]["rows"]
    first_issue = iss_payload["data"]["rows"][0]
    ov_det = client.get(
        f"/api/workbench/v1/master-overview/entities/{first_issue['domain']}/{first_issue['entity_ref']}",
        query_string={
            "scope": json.dumps({"view": "issues", "size": 50}),
        },
    )
    assert ov_det.status_code == 200, ov_det.get_json()


def test_b2b_material_import_m03_stock_concurrency_and_x02_create_defaults(env: Tuple[Any, Path]) -> None:
    """B2B：M03 物料导入仅改库存不标需确认、且预检后批次需求量变动不误报 409，停用仍需确认；
    X02 新增物料预检 after 补全默认启用态与库存 0。"""
    client, db_path = env
    mat1_ref = _ref(db_path, "material", "MAT1")
    batch_ref = _ref(db_path, "batch", "FREE-001")
    # 让 MAT1 被 FREE-001 批次需求引用
    det = _get_detail(client, batch_ref)["data"]
    assert (
        client.post(
            BASE + "/" + batch_ref + "/materials_update",
            json=_cmd(
                {
                    "expected_batch_revision": det["revision"],
                    "rows": [
                        {
                            "row_key": None,
                            "material_ref": mat1_ref,
                            "required_quantity": 6,
                            "available_quantity": 0,
                            "operation_ref": None,
                            "arrivals": [],
                        }
                    ],
                    "removed_keys": [],
                },
                "b2b-m03-bind",
            ),
        ).status_code
        == 200
    )

    def _upload_mat_csv(content: str) -> Dict[str, Any]:
        resp = client.post(
            "/api/workbench/v1/imports/material/preview",
            data={"format": "csv", "mode": "upsert", "file": (BytesIO(content.encode("utf-8-sig")), "mat.csv")},
            content_type="multipart/form-data",
        )
        assert resp.status_code == 200, resp.get_json()
        return resp.get_json()["data"]

    # 1) M03 + X02：仅改 MAT1 库存（requires_confirmation=False）+ 新增 MAT-X02（after 含默认 active 与 0）
    prev = _upload_mat_csv("物料编号,名称,规格,单位,库存数量\nMAT1,,,,125\nMAT-X02,默认测试料,D30,件,\n")
    assert prev["can_confirm"] is True
    by_code = {r["business_code"]: r for r in prev["rows"]}
    assert by_code["MAT1"]["requires_confirmation"] is False
    assert by_code["MAT1"]["reference_count"] == 1
    assert by_code["MAT-X02"]["result"] == "new"
    assert by_code["MAT-X02"]["reference_count"] == 0
    assert by_code["MAT-X02"]["after"]["status"] == "active"
    assert by_code["MAT-X02"]["after"]["stock_qty"] == 0

    # 预检后、确认前把 FREE-001 对 MAT1 的需求量从 6 改成 7（引用数仍为 1）
    det2 = _get_detail(client, batch_ref)["data"]
    req_key = det2["materials"]["requirements"][0]["row_key"]
    assert (
        client.post(
            BASE + "/" + batch_ref + "/materials_update",
            json=_cmd(
                {
                    "expected_batch_revision": det2["revision"],
                    "rows": [
                        {
                            "row_key": req_key,
                            "material_ref": mat1_ref,
                            "required_quantity": 7,
                            "available_quantity": 0,
                            "operation_ref": None,
                            "arrivals": [],
                        }
                    ],
                    "removed_keys": [],
                },
                "b2b-m03-req-6-to-7",
            ),
        ).status_code
        == 200
    )

    # 确认导入改库存仍成功（不再误报 409 stale_write）
    confirm = client.post(
        "/api/workbench/v1/imports/material/confirm",
        json=_cmd({"preview_ref": prev["preview_ref"]}, "b2b-m03-confirm"),
    )
    assert confirm.status_code == 200, confirm.get_json()

    # 2) 停用被引用物料可提交且标 requires_confirmation=True；缺编号行拒收且 business_code/reference_count 为 None
    prev_off = _upload_mat_csv("物料编号,状态\nMAT1,停用\n")
    assert prev_off["can_confirm"] is True
    assert prev_off["rows"][0]["result"] == "update"
    assert prev_off["rows"][0]["requires_confirmation"] is True
    assert prev_off["rows"][0]["reference_count"] == 1

    prev_missing = _upload_mat_csv("物料编号,状态\n,启用\n")
    assert prev_missing["can_confirm"] is False
    assert prev_missing["rows"][0]["result"] == "rejected"
    assert prev_missing["rows"][0]["business_code"] is None
    assert prev_missing["rows"][0]["reference_count"] is None

    # 3) M03：批量删除预检与确认统一读取行内 requirement_count（被引用拒删、新建未引用可删、无效 ref 给 None）
    mat_x02_ref = _ref(db_path, "material", "MAT-X02")
    missing_ref = "0" * 48
    bd_mix = client.post(
        "/api/workbench/v1/entities/material/bulk-preview",
        json={"action": "delete", "refs": [mat1_ref, mat_x02_ref, missing_ref], "scope": {}},
    )
    assert bd_mix.status_code == 200, bd_mix.get_json()
    bd_rows = bd_mix.get_json()["data"]["rows"]
    assert [(r["entity_ref"], r["result"], r["reference_count"]) for r in bd_rows] == [
        (mat1_ref, "rejected", 1),
        (mat_x02_ref, "delete", 0),
        (missing_ref, "rejected", None),
    ]
    bd_ok = client.post(
        "/api/workbench/v1/entities/material/bulk-preview",
        json={"action": "delete", "refs": [mat_x02_ref], "scope": {}},
    )
    assert bd_ok.status_code == 200 and bd_ok.get_json()["data"]["can_confirm"] is True
    bd_ok_data = bd_ok.get_json()["data"]
    bd_conf = client.post(
        "/api/workbench/v1/entities/material/bulk-confirm",
        json=_cmd({"preview_ref": bd_ok_data["preview_ref"]}, "b2b-m03-bulk-del"),
    )
    assert bd_conf.status_code == 200 and bd_conf.get_json()["data"]["deleted_count"] == 1


def test_aggregate_touch_triggers_24_and_batch_pinned_exclusion_and_parent_delete_revision(
    env: Tuple[Any, Path],
) -> None:
    """24 个子表 touch 触发器全部就位；wb_ref_batch_update 排除 pinned 不误推修订；含子表父记录删除后 active==0 且 revision > before_rev。"""
    _, db_path = env
    expected_touch_tables = (
        "batchoperations",
        "batchmaterials",
        "batchquantitysplits",
        "partoperations",
        "externalgroups",
        "batchexternalcontexts",
        "batchmaterialstages",
        "batchmaterialarrivals",
    )
    expected_triggers = {
        f"wb_ref_touch_{tbl}_{evt}" for tbl in expected_touch_tables for evt in ("insert", "update", "delete")
    }
    assert len(expected_triggers) == 24

    with closing(open_test_connection(str(db_path))) as conn:
        installed = {
            row[0]
            for row in conn.execute(
                "SELECT name FROM sqlite_master WHERE type='trigger' AND name LIKE 'wb_ref_touch_%'"
            )
        }
        assert expected_triggers <= installed

        def _rev(kind: str, key: str) -> Tuple[int, int]:
            row = conn.execute(
                "SELECT active, revision FROM WorkbenchEntityRefs WHERE kind=? AND entity_key=? ORDER BY rowid DESC LIMIT 1",
                (kind, key),
            ).fetchone()
            assert row is not None, (kind, key)
            return int(row[0]), int(row[1])

        # 1) wb_ref_batch_update 排除 pinned：切换 pinned 不推修订，改 remark 才推修订
        _, rev0 = _rev("batch", "FREE-001")
        conn.execute("UPDATE Batches SET pinned=1 WHERE batch_id='FREE-001'")
        conn.execute("UPDATE Batches SET pinned=0 WHERE batch_id='FREE-001'")
        assert _rev("batch", "FREE-001") == (1, rev0)
        conn.execute("UPDATE Batches SET remark='trig-remark' WHERE batch_id='FREE-001'")
        assert _rev("batch", "FREE-001")[1] > rev0

        # 2) PartOperations 确认章更新不误推零件修订，改工时才推零件修订
        _, p_rev0 = _rev("part", "P1")
        conn.execute("UPDATE PartOperations SET hours_confirmed_at=? WHERE id=21", (STAMP,))
        assert _rev("part", "P1") == (1, p_rev0)
        conn.execute("UPDATE PartOperations SET unit_us=3600000000 WHERE id=21")
        assert _rev("part", "P1")[1] > p_rev0

        # 3) 含子表（BatchOperations / BatchMaterials / BatchMaterialArrivals）父批写入推修订，删除后 active==0 且 revision > before_rev
        conn.execute(
            "INSERT INTO Batches(batch_id, part_no, part_name, quantity, due_date, priority, ready_status, "
            "remark, pinned, created_at, updated_at) "
            "VALUES ('TRIG-PARENT', 'P1', '轴套', 5, '2026-10-20', 'normal', 'no', '', 0, ?, ?)",
            (STAMP, STAMP),
        )
        _, b_rev1 = _rev("batch", "TRIG-PARENT")
        conn.execute(
            "INSERT INTO BatchOperations(op_code, batch_id, seq, op_type_id, op_type_name, source, setup_us, unit_us, created_at) "
            "VALUES ('TRIG-PARENT_01', 'TRIG-PARENT', 1, 'OT1', '车削', 'internal', 0, 1800000000, ?)",
            (STAMP,),
        )
        _, b_rev2 = _rev("batch", "TRIG-PARENT")
        assert b_rev2 > b_rev1
        req_id = conn.execute(
            "INSERT INTO BatchMaterials(batch_id, material_id, required_micro, available_micro, ready_status) "
            "VALUES ('TRIG-PARENT', 'MAT1', 5000000, 0, 'no')"
        ).lastrowid
        _, b_rev3 = _rev("batch", "TRIG-PARENT")
        assert b_rev3 > b_rev2
        conn.execute(
            "INSERT INTO BatchMaterialArrivals(requirement_id, arrival_date, qty_micro) VALUES (?, '2026-10-15', 5000000)",
            (req_id,),
        )
        _, before_del_rev = _rev("batch", "TRIG-PARENT")
        assert before_del_rev > b_rev3

        conn.execute("DELETE FROM Batches WHERE batch_id='TRIG-PARENT'")
        conn.commit()
        active_after, rev_after = _rev("batch", "TRIG-PARENT")
        assert active_after == 0 and rev_after > before_del_rev


def test_single_batch_preview_revision_guard_and_split_confirm_stale_priority(env: Tuple[Any, Path]) -> None:
    """B6-R1-A01：
    1) 子批修改备注推进 revision 后，缺 expected_batch_revision 调 unsplit-preview 返 400 invalid_input，
       持旧 revision 返 409 stale_write 且新备注完好保留，持新 revision 返 200；
    2) 预检拆出 4 件后将 6 件母批改小为 3 件，再调 split-confirm 必先命中身份变化返 409 stale_write（而非 422）。"""
    client, db_path = env
    free_ref = _ref(db_path, "batch", "FREE-001")

    # 1) 先拆出 2 件子批，再改子批备注推进其 revision
    sp_init = client.post(
        BASE + "/" + free_ref + "/split-preview",
        json={
            "input": {
                "as_of_date": TODAY,
                "quantity": 2,
                "expected_batch_revision": _get_detail(client, free_ref)["data"]["revision"],
            }
        },
    )
    assert sp_init.status_code == 200, sp_init.get_json()
    sp_init_data = sp_init.get_json()["data"]
    assert sp_init_data["can_confirm"] is True
    sp_done = client.post(
        BASE + "/" + free_ref + "/split-confirm",
        json=_cmd({"preview_ref": sp_init_data["preview_ref"]}, "b6-r1-a01-split-init"),
    )
    assert sp_done.status_code == 200, sp_done.get_json()
    child_ref = sp_done.get_json()["data"]["child_ref"]

    child_rev_old = _get_detail(client, child_ref)["data"]["revision"]
    upd_child = client.post(
        BASE + "/" + child_ref + "/update",
        json=_cmd(
            {"expected_batch_revision": child_rev_old, "fields": {"remark": "child-new-remark"}},
            "b6-r1-a01-child-remark",
        ),
    )
    assert upd_child.status_code == 200, upd_child.get_json()
    child_after = _get_detail(client, child_ref)["data"]
    child_rev_new = child_after["revision"]
    assert child_rev_new > child_rev_old and child_after["fields"]["remark"] == "child-new-remark"

    # 缺 expected_batch_revision -> 400 invalid_input
    _assert_err(
        client.post(BASE + "/" + child_ref + "/unsplit-preview", json={"input": {}}),
        "invalid_input",
        400,
    )
    # 持旧 revision -> 409 stale_write，且新备注完好保留
    _assert_err(
        client.post(
            BASE + "/" + child_ref + "/unsplit-preview",
            json={"input": {"expected_batch_revision": child_rev_old}},
        ),
        "stale_write",
        409,
    )
    assert _get_detail(client, child_ref)["data"]["fields"]["remark"] == "child-new-remark"
    # 持新 revision -> 200 且可撤拆还原 6 件母批
    unsp_ok = client.post(
        BASE + "/" + child_ref + "/unsplit-preview",
        json={"input": {"expected_batch_revision": child_rev_new}},
    )
    assert unsp_ok.status_code == 200, unsp_ok.get_json()
    unsp_data = unsp_ok.get_json()["data"]
    assert unsp_data["can_confirm"] is True
    unsp_conf = client.post(
        BASE + "/" + child_ref + "/unsplit-confirm",
        json=_cmd({"preview_ref": unsp_data["preview_ref"]}, "b6-r1-a01-unsplit-ok"),
    )
    assert unsp_conf.status_code == 200, unsp_conf.get_json()
    assert _get_detail(client, free_ref)["data"]["fields"]["quantity"] == 6

    # 2) 6 件母批预检拆出 4 件后将母批总量改小至 3 件，再调 split-confirm 必先命中 409 stale_write（而非 422）
    parent_rev = _get_detail(client, free_ref)["data"]["revision"]
    sp_four = client.post(
        BASE + "/" + free_ref + "/split-preview",
        json={"input": {"as_of_date": TODAY, "quantity": 4, "expected_batch_revision": parent_rev}},
    )
    assert sp_four.status_code == 200, sp_four.get_json()
    sp_four_data = sp_four.get_json()["data"]
    assert sp_four_data["can_confirm"] is True

    shrink_resp = client.post(
        BASE + "/" + free_ref + "/update",
        json=_cmd({"expected_batch_revision": parent_rev, "fields": {"quantity": 3}}, "b6-r1-a01-shrink-parent"),
    )
    assert shrink_resp.status_code == 200, shrink_resp.get_json()

    _assert_err(
        client.post(
            BASE + "/" + free_ref + "/split-confirm",
            json=_cmd({"preview_ref": sp_four_data["preview_ref"]}, "b6-r1-a01-split-stale"),
        ),
        "stale_write",
        409,
    )
    assert _get_detail(client, free_ref)["data"]["fields"]["quantity"] == 3
