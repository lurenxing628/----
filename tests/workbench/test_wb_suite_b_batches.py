"""Domain B 收口套件（批次管理域）：覆盖批次列表/筛选/排序/全选/Facets/创建/编辑/工序更新与模板同步/
物料与到料日齐套/十进制守恒拆批与撤拆/批量改复制删除/正式计划归属保护与撤出/固定批次/XLSX 模板与导入导出闭环。"""

from __future__ import annotations

import json
from contextlib import closing
from datetime import date, datetime, timedelta
from decimal import Decimal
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
        "plan_start_time, plan_end_time, end_includes_point) "
        "VALUES (?, ?, ?, ?, 1, 1, ?, '调度员', 'tester', 'seed', 'candidate_adoption', ?, 'seed', "
        "'none', ?, 0, '{\"mode\":\"standard\"}', ?, ?, 0)",
        (version, plan_ref, start_iso, STAMP, f"seed-ver-{version}", new_ref(), STAMP, start_iso, end_iso),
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
            "INSERT INTO BatchOperations(id, op_code, batch_id, piece_id, seq, op_type_id, op_type_name, "
            "source, machine_id, operator_id, supplier_id, setup_us, unit_us, ext_us, created_at) VALUES "
            "(31, 'FREE-001_01', 'FREE-001', NULL, 1, 'OT1', '车削', 'internal', 'M1', 'O1', NULL, 1800000000, 900000000, NULL, ?), "
            "(32, 'INPLAN-001_01', 'INPLAN-001', NULL, 1, 'OT1', '车削', 'internal', 'M1', 'O1', NULL, 0, 900000000, NULL, ?)",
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


def _cmd(context: Dict[str, Any], payload: Dict[str, Any], key: str) -> Dict[str, Any]:
    rkey = key if len(key) >= 16 else f"wb-suite-b-{key}"
    return {"request_key": rkey, "write_token": context["write_token"], "input": payload}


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

    # 全选与列 Facets 绑定读快照；空快照被拒绝
    base_scope = {"sort": "plan_code", "direction": "asc"}
    all_list = client.post(BASE + "/query", json=base_scope).get_json()
    bound_scope = dict(base_scope, snapshot_ref=all_list["meta"]["snapshot_ref"])
    sel = client.post(BASE + "/selection", json=bound_scope).get_json()
    assert sel["ok"] is True and len(sel["data"]["refs"]) == 2
    facet = client.post(BASE + "/facets", json={"scope": bound_scope, "field": "plan_code"}).get_json()
    assert facet["ok"] is True and set(facet["data"]["values"]) >= {"PLAN-A", "PLAN-B"}
    _assert_err(client.post(BASE + "/selection", json={}), "invalid_input", 400)

    # 候选目录（全局与单工序）
    catalog = client.get(BASE + "/choices")
    assert catalog.status_code == 200 and len(catalog.get_json()["data"]["parts"]) >= 1
    free_ref = _ref(db_path, "batch", "FREE-001")
    op_ref = _get_detail(client, free_ref)["data"]["operations"][0]["ref"]
    op_choices = client.get(BASE + "/choices", query_string={"batch_ref": free_ref, "operation_ref": op_ref})
    assert op_choices.status_code == 200 and len(op_choices.get_json()["data"]["machines"]) >= 1
    _assert_err(client.get(BASE + "/choices", query_string={"batch_ref": free_ref}), "invalid_input", 400)


def test_batch_create_update_idempotency_stale_write_and_input_validation(env: Tuple[Any, Path]) -> None:
    client, db_path = env
    part_ref = _ref(db_path, "part", "P1")
    create_ctx = _get_list(client)["data"]["create_context"]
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
            json=_cmd(
                create_ctx, {"business_code": bad_code, "part_ref": part_ref, "fields": base_fields}, f"bad-c-{idx:02d}"
            ),
        )
        _assert_err(resp, "invalid_input", 422)

    # 正常创建自动生成模板工序，同 request_key 重放幂等
    payload = {"business_code": "NEW-001", "part_ref": part_ref, "fields": base_fields}
    created = client.post(BASE + "/create", json=_cmd(create_ctx, payload, "batch-create-0001"))
    assert created.status_code == 200, created.get_json()
    new_ref = created.get_json()["data"]["entity_ref"]
    replay = client.post(BASE + "/create", json=_cmd(create_ctx, payload, "batch-create-0001"))
    assert replay.status_code == 200 and replay.get_json()["data"]["entity_ref"] == new_ref

    detail = _get_detail(client, new_ref)["data"]
    assert detail["business_code"] == "NEW-001" and len(detail["operations"]) == 1

    # 并发篡改零件后用旧写票更新应返回 stale_write 且零脏写
    stale_ctx = detail["write_context"]
    with closing(open_test_connection(str(db_path))) as conn:
        conn.execute("UPDATE Parts SET remark='concurrent-change' WHERE part_no='P1'")
        conn.commit()
    stale_resp = client.post(
        BASE + "/" + new_ref + "/update",
        json=_cmd(stale_ctx, {"fields": {"remark": "must-reject"}}, "batch-stale-upd-01"),
    )
    _assert_err(stale_resp, "stale_write", 409)
    assert _get_detail(client, new_ref)["data"]["fields"]["remark"] == "new-batch"

    # 刷新详情拿到新写票后正常更新
    fresh_ctx = _get_detail(client, new_ref)["data"]["write_context"]
    ok_upd = client.post(
        BASE + "/" + new_ref + "/update",
        json=_cmd(fresh_ctx, {"fields": {"quantity": 12, "remark": "updated"}}, "batch-fresh-upd-01"),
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
            detail["data"]["write_context"], {"operation_ref": op_ref, "fields": {"unit_hours": 1.5}}, "op-upd-0001"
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
    after_tpl = _get_detail(client, free_ref)
    preview = client.post(
        BASE + "/" + free_ref + "/sync-preview",
        json={"input": {}, "snapshot_ref": after_tpl["meta"]["snapshot_ref"]},
    )
    assert preview.status_code == 200, preview.get_json()
    pdata = preview.get_json()["data"]
    # 人工编辑过的第 1 道工序与模板新工时产生真实冲突，必须显式传入 keep_batch 后才允许确认
    assert pdata["can_confirm"] is False
    pending_ops = [item["operation_ref"] for item in pdata["changes"] if item["disposition"] == "pending"]
    assert pending_ops == [op_ref]
    preview = client.post(
        BASE + "/" + free_ref + "/sync-preview",
        json={"input": {"choices": {op_ref: "keep_batch"}}, "snapshot_ref": after_tpl["meta"]["snapshot_ref"]},
    )
    assert preview.status_code == 200, preview.get_json()
    pdata = preview.get_json()["data"]
    assert pdata["can_confirm"] is True
    confirm = client.post(
        BASE + "/" + free_ref + "/sync-confirm",
        json=_cmd(pdata["write_context"], {"preview_ref": pdata["preview_ref"]}, "sync-confirm-0001"),
    )
    assert confirm.status_code == 200, confirm.get_json()
    synced_ops = _get_detail(client, free_ref)["data"]["operations"]
    assert len(synced_ops) == 2 and synced_ops[0]["unit_hours"] == 1.5 and synced_ops[1]["source"] == "external"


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

    ctx = _get_detail(client, main_ref)["data"]["write_context"]
    assert (
        client.post(
            BASE + "/" + main_ref + "/update",
            json=_cmd(ctx, {"fields": {"quantity": quantity}}, "sp-qty-0001"),
        ).status_code
        == 200
    )

    arrivals = [{"arrival_date": d, "quantity": q} for d, q in arrival_spec]
    ctx = _get_detail(client, main_ref)["data"]["write_context"]
    mat_resp = client.post(
        BASE + "/" + main_ref + "/materials_update",
        json=_cmd(
            ctx,
            {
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

    def _mat_state(ref: str) -> Tuple[Tuple[Decimal, Decimal, Decimal], Dict[str, Decimal]]:
        req_row = _get_detail(client, ref)["data"]["materials"]["requirements"][0]
        by_date: Dict[str, Decimal] = {}
        for arr in req_row["arrivals"]:
            day = arr["arrival_date"]
            by_date[day] = by_date.get(day, Decimal("0")) + Decimal(str(arr["quantity"]))
        arr_sum = sum(by_date.values(), Decimal("0"))
        return (
            Decimal(str(req_row["required_quantity"])),
            Decimal(str(req_row["available_quantity"])),
            arr_sum,
        ), by_date

    def _merge_dates(left: Dict[str, Decimal], right: Dict[str, Decimal]) -> Dict[str, Decimal]:
        merged = dict(left)
        for day, qty in right.items():
            merged[day] = merged.get(day, Decimal("0")) + qty
        return merged

    original, original_dates = _mat_state(main_ref)
    cards: Dict[str, str] = {"main": main_ref}
    for idx, step in enumerate(steps):
        if step[0] == "split":
            _, src_name, split_qty, child_name = step
            src_ref = cards[src_name]
            before_src, before_dates = _mat_state(src_ref)
            snap = _get_detail(client, src_ref)["meta"]["snapshot_ref"]
            prev = client.post(
                BASE + "/" + src_ref + "/split-preview",
                json={"input": {"as_of_date": TODAY, "quantity": split_qty}, "snapshot_ref": snap},
            )
            assert prev.status_code == 200, prev.get_json()
            pdata = prev.get_json()["data"]
            assert pdata["can_confirm"] is True
            conf = client.post(
                BASE + "/" + src_ref + "/split-confirm",
                json=_cmd(pdata["write_context"], {"preview_ref": pdata["preview_ref"]}, f"split-step-{idx:03d}"),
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
            snap = _get_detail(client, card_ref)["meta"]["snapshot_ref"]
            prev = client.post(BASE + "/" + card_ref + "/unsplit-preview", json={"input": {}, "snapshot_ref": snap})
            assert prev.status_code == 200, prev.get_json()
            pdata = prev.get_json()["data"]
            assert pdata["can_confirm"] is True
            mat_preview = pdata["materials"][0]
            planned_arrivals = mat_preview["after"]["arrivals"]
            parent_arr = mat_preview["parent"]["arrivals"] if mat_preview["parent"] else []
            child_arr = mat_preview["child"]["arrivals"] if mat_preview["child"] else []
            expected_arrivals = (
                sorted(parent_arr + child_arr, key=lambda a: (a["arrival_date"], Decimal(str(a["quantity"]))))
                if child_arr
                else parent_arr
            )

            def _arrival_ids() -> List[int]:
                with closing(open_test_connection(str(db_path))) as conn:
                    return [r[0] for r in conn.execute("SELECT id FROM BatchMaterialArrivals ORDER BY id").fetchall()]

            before_ids = _arrival_ids()
            conf = client.post(
                BASE + "/" + card_ref + "/unsplit-confirm",
                json=_cmd(pdata["write_context"], {"preview_ref": pdata["preview_ref"]}, f"unsplit-step-{idx:03d}"),
            )
            assert conf.status_code == 200, conf.get_json()
            if arrival_spec:
                # M10：同日多笔分次到料归回后保留每笔不按天合并，预览与落库逐笔对齐；无子批退料不重写父批到料主键。
                stored_arrivals = _get_detail(client, main_ref)["data"]["materials"]["requirements"][0]["arrivals"]
                assert planned_arrivals == expected_arrivals == stored_arrivals
                if child_arr:
                    assert [a["quantity"] for a in stored_arrivals if a["arrival_date"] == TODAY] == [
                        0.007142,
                        0.022858,
                        0.05,
                    ]
                else:
                    assert before_ids and _arrival_ids() == before_ids

    assert _mat_state(main_ref) == (original, original_dates)
    assert _get_detail(client, main_ref)["data"]["fields"]["quantity"] == quantity


def test_split_boundary_guards_and_bulk_copy_update_delete_atomic(env: Tuple[Any, Path]) -> None:
    client, db_path = env
    free_ref = _ref(db_path, "batch", "FREE-001")
    snap = _get_detail(client, free_ref)["meta"]["snapshot_ref"]

    # 超出母批留 1 件上限被拒绝；合法数量拆批预检返回 maximum_quantity=5 且无料时 startable_quantity=None
    _assert_err(
        client.post(
            BASE + "/" + free_ref + "/split-preview",
            json={"input": {"as_of_date": TODAY, "quantity": 6}, "snapshot_ref": snap},
        ),
        "invalid_input",
        422,
    )
    ok_split = client.post(
        BASE + "/" + free_ref + "/split-preview",
        json={"input": {"as_of_date": TODAY, "quantity": 2}, "snapshot_ref": snap},
    )
    assert ok_split.status_code == 200
    sdata = ok_split.get_json()["data"]
    assert sdata["has_materials"] is False and sdata["startable_quantity"] is None and sdata["maximum_quantity"] == 5

    # 批量改字段、复制（自动避重顺延）与删除
    def _bulk(
        action: str, refs: List[str], patch: Optional[Dict[str, Any]] = None, key: str = "bulk-0001"
    ) -> Dict[str, Any]:
        ls = _get_list(client)
        p = client.post(
            BASE + "/bulk-preview",
            json={
                "scope": {},
                "snapshot_ref": ls["meta"]["snapshot_ref"],
                "input": {"action": action, "refs": refs, "patch": patch or {}},
            },
        )
        assert p.status_code == 200, p.get_json()
        pdata = p.get_json()["data"]
        assert pdata["can_confirm"] is True
        c = client.post(
            BASE + "/bulk-confirm", json=_cmd(pdata["write_context"], {"preview_ref": pdata["preview_ref"]}, key)
        )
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
    assert detail["write_context"]["capabilities"]["batch.withdraw"] is True
    assert detail["write_context"]["capabilities"]["batch.delete"] is False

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
    fresh_ctx = _get_detail(client, inplan_ref)["data"]["write_context"]
    _assert_err(
        client.post(
            BASE + "/" + inplan_ref + "/update",
            json=_cmd(fresh_ctx, {"fields": {"quantity": 12}}, "inplan-qty-reject"),
        ),
        "constraint_conflict",
        409,
    )
    assert (
        client.post(
            BASE + "/" + inplan_ref + "/update",
            json=_cmd(fresh_ctx, {"fields": {"remark": "note-ok"}}, "inplan-remark-ok"),
        ).status_code
        == 200
    )

    # 撤出后状态变为 withdrawn，不可重复撤出，且结构门放行允许删除
    w_ctx = _get_detail(client, inplan_ref)["data"]["write_context"]
    withdraw_payload = {"declared_operator": "调度员", "reason": "客户改期"}
    w_resp = client.post(
        BASE + "/" + inplan_ref + "/withdraw",
        json=_cmd(w_ctx, withdraw_payload, "withdraw-0001"),
    )
    assert w_resp.status_code == 200 and w_resp.get_json()["data"]["version"] == 7
    after_w = _get_detail(client, inplan_ref)["data"]
    assert after_w["plan_membership"] == {"state": "withdrawn", "version": 7}
    assert after_w["write_context"]["capabilities"]["batch.delete"] is True
    _assert_err(
        client.post(BASE + "/" + inplan_ref + "/withdraw", json=_cmd(w_ctx, withdraw_payload, "withdraw-0002")),
        "constraint_conflict",
        409,
    )


def test_batch_xlsx_template_import_issues_and_export_roundtrip(env: Tuple[Any, Path]) -> None:
    client, db_path = env
    # 1) 模板下载
    tpl = client.get(BASE + "/template")
    assert tpl.status_code == 200 and tpl.headers["X-Workbench-Row-Count"] == "0" and len(tpl.data) > 100

    def _import_preview(mode: str, content: bytes, snap_ref: str, name: str) -> Dict[str, Any]:
        resp = client.post(
            BASE + "/import-preview",
            data={"mode": mode, "scope": json.dumps({}), "snapshot_ref": snap_ref, "file": (BytesIO(content), name)},
            content_type="multipart/form-data",
        )
        assert resp.status_code == 200, resp.get_json()
        return resp.get_json()["data"]

    # 2) 导入预检：含非法行拒绝确认并可下载问题清单 CSV
    snap = _get_list(client)["meta"]["snapshot_ref"]
    bad_xlsx = write_batch_file(
        [
            [" B-PAD ", None, "P1", 5, "2026-10-20", "普通", "齐套", "", "", "未开工", "齐套"],
            ["B-MISS", None, "NO-SUCH-PART", 5, "2026-10-20", "普通", "齐套", "", "", "未开工", "齐套"],
        ]
    )
    bdata = _import_preview("append", bad_xlsx, snap, "bad.xlsx")
    assert bdata["can_confirm"] is False and bdata["write_context"] is None
    issues_csv = client.get(BASE + "/import-errors", query_string={"preview_ref": bdata["preview_ref"]})
    assert issues_csv.status_code == 200 and "B-MISS" in issues_csv.data.decode("utf-8-sig")

    # 3) 合法文件追加导入（含内部空格批号保真与真实齐套日期）+ 确认落库
    future_day = (date.today() + timedelta(days=10)).isoformat()

    ok_xlsx = write_batch_file(
        [["IMP 001", "PLAN-IMP", "P1", 9, future_day, "普通", "齐套", future_day, "from-xlsx", "未开工", "齐套"]]
    )
    odata = _import_preview("append", ok_xlsx, snap, "ok.xlsx")
    assert odata["can_confirm"] is True, odata["rows"]
    conf = client.post(
        BASE + "/import-confirm",
        json=_cmd(odata["write_context"], {"preview_ref": odata["preview_ref"]}, "batch-imp-0001"),
    )
    assert conf.status_code == 200, conf.get_json()
    imp_ref = _ref(db_path, "batch", "IMP 001")
    assert _get_detail(client, imp_ref)["data"]["fields"]["quantity"] == 9

    # 4) 导出预检与下载 + M02（9 个可填列禁纯空白、三列“清除”与 \清除往返对称）
    after_list = client.post(BASE + "/query", json={"query": "IMP 001"}).get_json()
    exp_scope = {"query": "IMP 001", "snapshot_ref": after_list["meta"]["snapshot_ref"]}
    exp_prev = client.post(BASE + "/export-preview", json={"selection": "filtered", "scope": exp_scope})
    assert exp_prev.status_code == 200 and exp_prev.get_json()["data"]["count"] == 1
    exp_dl = client.get(BASE + "/export", query_string={"export_ref": exp_prev.get_json()["data"]["export_ref"]})
    assert exp_dl.status_code == 200 and exp_dl.headers["X-Workbench-Row-Count"] == "1" and len(exp_dl.data) > 100

    rt_snap = _get_list(client)["meta"]["snapshot_ref"]
    rt_prev = _import_preview("overwrite", exp_dl.data, rt_snap, "roundtrip.xlsx")
    assert rt_prev["can_confirm"] is True and [r["action"] for r in rt_prev["rows"]] == ["unchanged"]

    # 9 个可填列全覆盖纯空白拒收 + 不可清空枚举列拒收“清除”
    import openpyxl

    from core.models.workbench_batch_file import HEADERS as BATCH_HEADERS
    from core.models.workbench_table_descriptor import WHITESPACE_ONLY_CELL_MESSAGE

    base_row = ["IMP 001", None, "P1", 9, future_day, "普通", "齐套", future_day, "ok", "未开工", "齐套"]
    ws_rows = [base_row[:i] + ["   "] + base_row[i + 1 :] for i in range(9)] + [
        ["IMP 001", None, "P1", 9, future_day, "清除", "齐套", future_day, "", "未开工", "齐套"]
    ]
    ws_prev = _import_preview("append", write_batch_file(ws_rows), rt_snap, "ws.xlsx")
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
    clr_prev = _import_preview("overwrite", clr_xlsx, rt_snap, "clear.xlsx")
    assert clr_prev["can_confirm"] is True, clr_prev["rows"]
    assert (
        client.post(
            BASE + "/import-confirm",
            json=_cmd(clr_prev["write_context"], {"preview_ref": clr_prev["preview_ref"]}, "batch-m02-clear-01"),
        ).status_code
        == 200
    )
    imp_fields = _get_detail(client, imp_ref)["data"]["fields"]
    assert (imp_fields["due_date"], imp_fields["ready_date"], imp_fields["remark"]) == (None, None, None)
    lit_ref = _ref(db_path, "batch", "清除")
    assert _get_detail(client, lit_ref)["data"]["fields"]["remark"] == "清除"

    # 导出清空后的 IMP 001 直接核 3 处“清除”单元格，并验证字面“清除”导出回导全 unchanged
    def _export_query(q: str) -> bytes:
        lst = client.post(BASE + "/query", json={"query": q}).get_json()
        ep = client.post(
            BASE + "/export-preview",
            json={"selection": "filtered", "scope": {"query": q, "snapshot_ref": lst["meta"]["snapshot_ref"]}},
        ).get_json()["data"]
        dl = client.get(BASE + "/export", query_string={"export_ref": ep["export_ref"]})
        assert dl.status_code == 200
        return dl.data

    wb_clr = openpyxl.load_workbook(BytesIO(_export_query("IMP 001")), data_only=True)
    try:
        ws_clr = wb_clr.worksheets[0]
        hdrs = [c.value for c in ws_clr[1]]
        vals = dict(zip(hdrs, [c.value for c in ws_clr[2]]))
    finally:
        wb_clr.close()
    assert (vals["交期"], vals["齐套日期"], vals["备注"]) == ("清除", "清除", "清除")
    lit_rt = _import_preview(
        "overwrite", _export_query("清除"), _get_list(client)["meta"]["snapshot_ref"], "lit_rt.xlsx"
    )
    assert lit_rt["can_confirm"] is True and [r["action"] for r in lit_rt["rows"]] == ["unchanged"]

    # 5) M09：空需求手工标齐套空列表保存保原态；稀疏更新不改写未提交行；删除最后一条物料需求置回 'no'
    m09_ref = _ref(db_path, "batch", "FREE-001")

    def _save_mats(rows: List[Dict[str, Any]], removed: List[str], key: str) -> Dict[str, Any]:
        resp = client.post(
            BASE + "/" + m09_ref + "/materials_update",
            json=_cmd(
                _get_detail(client, m09_ref)["data"]["write_context"], {"rows": rows, "removed_keys": removed}, key
            ),
        )
        assert resp.status_code == 200, resp.get_json()
        return resp.get_json()

    assert (
        client.post(
            BASE + "/" + m09_ref + "/update",
            json=_cmd(
                _get_detail(client, m09_ref)["data"]["write_context"],
                {"fields": {"ready_status": "yes"}},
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
                before_qty["write_context"],
                {"fields": {"quantity": before_qty["fields"]["quantity"] + 1}},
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
        json={"scope": dict(base_scope, snapshot_ref=sql_resp.get_json()["meta"]["snapshot_ref"]), "field": "quantity"},
    )
    assert facets.status_code == 200, facets.get_json()
    assert facets.get_json()["data"]["values"] == [2, 3, 10, 100]
