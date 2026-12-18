"""资源侧工艺确认章结算、工种改名保章与最后一家可用供应商终态保护回归。"""

from __future__ import annotations

import sqlite3
from contextlib import closing
from datetime import datetime, timedelta
from io import BytesIO
from uuid import uuid4

from core.models.workbench_resource_file import column_label
from core.services.process.workflow_settlement import settle_part_workflows
from core.services.process.workflow_state import confirmation_stamp
from tests.workbench.resource_file_support import file_bytes
from web.runtime_host import install_wall_clock

BASE = "/api/workbench/v1"
LAST_AVAILABLE = "全厂至少要保留一家可用供应商，不能停用或删除最后一家可用供应商。"


def _db(db_path):
    conn = sqlite3.connect(db_path)
    conn.row_factory = sqlite3.Row
    return closing(conn)


def _list(client, kind, **query):
    resp = client.get(f"{BASE}/entities/{kind}", query_string=query)
    assert resp.status_code == 200, resp.get_data(as_text=True)
    return resp.get_json()


def _detail(client, kind, ref):
    resp = client.get(f"{BASE}/entities/{kind}/{ref}")
    assert resp.status_code == 200, resp.get_data(as_text=True)
    return resp.get_json()["data"]


def _create(client, kind, code, *, label=None, fields=None, relationships=None):
    token = _list(client, kind)["data"]["create_context"]["write_token"]
    payload = {"business_code": code, "label": label or f"Name-{code}", "fields": fields or {}}
    if relationships is not None:
        payload["relationships"] = relationships
    resp = client.post(
        f"{BASE}/entities/{kind}/create",
        json={"request_key": f"create-{kind}-{code}-{uuid4().hex[:8]}", "write_token": token, "input": payload},
    )
    assert resp.status_code == 200, resp.get_data(as_text=True)
    return resp.get_json()["data"]["entity_ref"]


def _update(client, kind, ref, payload, *, context=None):
    ctx = context or _detail(client, kind, ref)["write_context"]
    return client.post(
        f"{BASE}/entities/{kind}/{ref}/update",
        json={"request_key": f"update-{kind}-{uuid4().hex[:12]}", "write_token": ctx["write_token"], "input": payload},
    )


def _delete(client, kind, ref, *, context=None):
    ctx = context or _detail(client, kind, ref)["write_context"]
    return client.post(
        f"{BASE}/entities/{kind}/{ref}/delete",
        json={"request_key": f"delete-{kind}-{uuid4().hex[:12]}", "write_token": ctx["write_token"], "input": {}},
    )


def _delete_policy(context):
    reasons = [row["message"] for row in context["blocked_reasons"] if row["action"] == "supplier.delete"]
    return context["capabilities"]["supplier.delete"], reasons


def _listed_policies(client):
    plain = {row["business_code"]: row["write_context"] for row in _list(client, "supplier")["data"]["entities"]}
    resp = client.post(f"{BASE}/entities/supplier/query", json={})
    assert resp.status_code == 200, resp.get_data(as_text=True)
    queried = {row["business_code"]: row["write_context"] for row in resp.get_json()["data"]["entities"]}
    assert {code: _delete_policy(context) for code, context in queried.items()} == {
        code: _delete_policy(context) for code, context in plain.items()}
    return {code: _delete_policy(context) for code, context in plain.items()}


def _bulk_delete_preview(client, kind, refs):
    listed = _list(client, kind)
    resp = client.post(
        f"{BASE}/entities/{kind}/bulk-preview",
        json={"action": "delete", "refs": refs, "scope": {}, "snapshot_ref": listed["meta"]["snapshot_ref"]},
    )
    assert resp.status_code == 200, resp.get_data(as_text=True)
    return resp.get_json()["data"]


def _bulk_delete_confirm(client, kind, preview):
    return client.post(
        f"{BASE}/entities/{kind}/bulk-confirm",
        json={
            "request_key": f"bulk-del-{kind}-{uuid4().hex[:12]}",
            "write_token": preview["write_context"]["write_token"],
            "input": {"preview_ref": preview["preview_ref"]},
        },
    )


def _import_preview(client, kind, rows, headers, *, category=None):
    chinese_headers = tuple(column_label(kind, key) for key in headers)
    content = file_bytes(rows, headers=chinese_headers)
    data = {"file": (BytesIO(content), f"{kind}.csv"), "format": "csv", "mode": "upsert"}
    if category is not None:
        data["category"] = category
    resp = client.post(f"{BASE}/imports/{kind}/preview", data=data, content_type="multipart/form-data")
    assert resp.status_code == 200, resp.get_data(as_text=True)
    return resp.get_json()["data"]


def _import_confirm(client, kind, preview):
    return client.post(
        f"{BASE}/imports/{kind}/confirm",
        json={
            "request_key": f"import-{kind}-{uuid4().hex[:12]}",
            "write_token": preview["write_context"]["write_token"],
            "input": {"preview_ref": preview["preview_ref"]},
        },
    )


def _seed_part(db_path, part_no, ops, *, settle_at):
    with _db(db_path) as conn:
        conn.execute(
            "INSERT INTO Parts(part_no, part_name, route_raw, route_parsed) VALUES (?, ?, ?, 'yes')",
            (part_no, f"Part-{part_no}", "10工序"),
        )
        conn.executemany(
            "INSERT INTO PartOperations(part_no, seq, op_type_id, op_type_name, source, supplier_id, "
            "ext_us, setup_us, unit_us, status) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, 'active')",
            [
                (
                    part_no, op["seq"], op["op_type_id"], op["op_type_name"], op["source"],
                    op.get("supplier_id"), op.get("ext_us"), op.get("setup_us"), op.get("unit_us"),
                )
                for op in ops
            ],
        )
        settle_part_workflows(conn, [part_no], now=settle_at)
        conn.commit()


def _part_stamps(db_path, part_no):
    with _db(db_path) as conn:
        part = dict(
            conn.execute(
                "SELECT route_confirmed_at, source_confirmed_at, hours_confirmed_at FROM Parts WHERE part_no=?",
                (part_no,),
            ).fetchone()
        )
        ops = {
            row["seq"]: {
                "supplier_id": row["supplier_id"],
                "source_confirmed_at": row["source_confirmed_at"],
                "hours_confirmed_at": row["hours_confirmed_at"],
            }
            for row in conn.execute(
                "SELECT seq, supplier_id, source_confirmed_at, hours_confirmed_at "
                "FROM PartOperations WHERE part_no=? ORDER BY seq",
                (part_no,),
            )
        }
        return part, ops


def test_op_type_rename_and_legal_category_relaxation_keep_ready_stamps_via_form_and_import(app_client, db_path):
    t0 = datetime(2026, 11, 1, 9, 0, 0)
    install_wall_clock(app_client.application, lambda: datetime(2026, 11, 1, 10, 0, 0))

    ot_in = _create(app_client, "op_type", "OT-IN", label="车削", fields={"category": "internal"})
    ot_ex = _create(app_client, "op_type", "OT-EX", label="热处理", fields={"category": "external"})
    _create(app_client, "supplier", "SUP-A", fields={"default_days": 3}, relationships={"op_type_refs": [ot_ex]})

    _seed_part(
        db_path,
        "P-KEEP",
        [
            {"seq": 10, "op_type_id": "OT-IN", "op_type_name": "车削", "source": "internal", "setup_us": 3600000000, "unit_us": 1800000000},
            {"seq": 20, "op_type_id": "OT-EX", "op_type_name": "热处理", "source": "external", "supplier_id": "SUP-A", "ext_us": 259200000000},
        ],
        settle_at=t0,
    )
    before_part, before_ops = _part_stamps(db_path, "P-KEEP")
    assert before_part["hours_confirmed_at"] == confirmation_stamp(t0)

    # 1) 表单工种改名：三枚章与工序章完全保留
    renamed = _update(app_client, "op_type", ot_in, {"label": "精车削"})
    assert renamed.status_code == 200, renamed.get_data(as_text=True)
    assert _part_stamps(db_path, "P-KEEP") == (before_part, before_ops)

    # 2) 文件导入工种改名 + 改备注：三枚章完全保留
    imp_rename = _import_preview(
        app_client,
        "op_type",
        [("OT-EX", "真空热处理", "备注改了")],
        ("business_code", "label", "remark"),
        category="external",
    )
    assert imp_rename["can_confirm"] is True
    assert _import_confirm(app_client, "op_type", imp_rename).status_code == 200
    assert _part_stamps(db_path, "P-KEEP") == (before_part, before_ops)

    # 3) 有工序在用的工种只能放宽成“自制和外协都可”：表单放宽自制工种、文件放宽外协工种都合法，
    #    引用它们的 P-KEEP 照常结算，原本已就绪，不翻转也不重写旧时刻
    relaxed = _update(app_client, "op_type", ot_in, {"fields": {"category": "both"}})
    assert relaxed.status_code == 200, relaxed.get_data(as_text=True)
    assert _part_stamps(db_path, "P-KEEP") == (before_part, before_ops)
    imp_relax = _import_preview(
        app_client,
        "op_type",
        [("OT-EX", "自制和外协都可")],
        ("business_code", "category"),
        category="external",
    )
    assert imp_relax["can_confirm"] is True, imp_relax["rows"]
    assert _import_confirm(app_client, "op_type", imp_relax).status_code == 200
    assert _part_stamps(db_path, "P-KEEP") == (before_part, before_ops)


def test_supplier_bidirectional_settlement_and_non_settling_edits(app_client, db_path):
    t0 = datetime(2026, 11, 2, 9, 0, 0)
    t1 = datetime(2026, 11, 2, 10, 0, 0)
    t2 = datetime(2026, 11, 2, 11, 0, 0)
    t3 = datetime(2026, 11, 2, 12, 0, 0)
    current_time = [t1]
    install_wall_clock(app_client.application, lambda: current_time[0])

    ot_ex = _create(app_client, "op_type", "OT-EX", label="热处理", fields={"category": "external"})
    sup_a = _create(app_client, "supplier", "SUP-A", fields={"default_days": 3}, relationships={"op_type_refs": [ot_ex]})
    _create(app_client, "supplier", "SUP-KEEP", fields={"default_days": 2}, relationships={"op_type_refs": [ot_ex]})

    _seed_part(
        db_path,
        "P-SUP",
        [{"seq": 20, "op_type_id": "OT-EX", "op_type_name": "热处理", "source": "external", "supplier_id": "SUP-A", "ext_us": 259200000000}],
        settle_at=t0,
    )
    initial_part, initial_ops = _part_stamps(db_path, "P-SUP")
    assert initial_part["hours_confirmed_at"] == confirmation_stamp(t0)

    # 改名、改备注、改默认周期：不结算、不改章
    resp = _update(app_client, "supplier", sup_a, {"label": "新热处理厂", "fields": {"remark": "改备注", "default_days": 5}})
    assert resp.status_code == 200, resp.get_data(as_text=True)
    assert _part_stamps(db_path, "P-SUP") == (initial_part, initial_ops)

    # 停用 SUP-A：清归属与工时章，保留路线章，且不清 PartOperations.supplier_id
    resp = _update(app_client, "supplier", sup_a, {"fields": {"status": "inactive"}})
    assert resp.status_code == 200, resp.get_data(as_text=True)
    off_part, off_ops = _part_stamps(db_path, "P-SUP")
    assert off_part == {"route_confirmed_at": confirmation_stamp(t0), "source_confirmed_at": None, "hours_confirmed_at": None}
    assert off_ops[20] == {"supplier_id": "SUP-A", "source_confirmed_at": None, "hours_confirmed_at": None}

    # 重新启用 SUP-A：自动结算恢复就绪
    current_time[0] = t2
    resp = _update(app_client, "supplier", sup_a, {"fields": {"status": "active"}})
    assert resp.status_code == 200, resp.get_data(as_text=True)
    back_part, back_ops = _part_stamps(db_path, "P-SUP")
    assert back_part["source_confirmed_at"] == confirmation_stamp(t2)
    assert back_part["hours_confirmed_at"] == confirmation_stamp(t2)
    assert back_ops[20]["hours_confirmed_at"] == confirmation_stamp(t2)

    # 移除承接工种 -> 清章；加回承接工种 -> 自动结算恢复就绪
    resp = _update(app_client, "supplier", sup_a, {"relationships": {"op_type_refs": []}})
    assert resp.status_code == 200, resp.get_data(as_text=True)
    no_cap_part, _ = _part_stamps(db_path, "P-SUP")
    assert no_cap_part["source_confirmed_at"] is None and no_cap_part["hours_confirmed_at"] is None

    current_time[0] = t3
    resp = _update(app_client, "supplier", sup_a, {"relationships": {"op_type_refs": [ot_ex]}})
    assert resp.status_code == 200, resp.get_data(as_text=True)
    restored_part, _ = _part_stamps(db_path, "P-SUP")
    assert restored_part["source_confirmed_at"] == confirmation_stamp(t3)
    assert restored_part["hours_confirmed_at"] == confirmation_stamp(t3)


def test_supplier_import_swaps_sole_active_supplier_and_settles_once(app_client, db_path):
    t0 = datetime(2026, 11, 3, 9, 0, 0)
    t1 = datetime(2026, 11, 3, 10, 0, 0)
    t2 = datetime(2026, 11, 3, 11, 0, 0)

    ot_ex = _create(app_client, "op_type", "OT-EX", label="电镀", fields={"category": "external"})
    _create(app_client, "supplier", "SUP-OLD", fields={"default_days": 2}, relationships={"op_type_refs": [ot_ex]})
    _create(
        app_client,
        "supplier",
        "SUP-ALT",
        fields={"default_days": 3, "status": "inactive"},
        relationships={"op_type_refs": [ot_ex]},
    )
    _create(
        app_client,
        "supplier",
        "SUP-ALT2",
        fields={"default_days": 4, "status": "inactive"},
        relationships={"op_type_refs": [ot_ex]},
    )

    _seed_part(
        db_path,
        "P-OLD",
        [{"seq": 10, "op_type_id": "OT-EX", "op_type_name": "电镀", "source": "external", "supplier_id": "SUP-OLD", "ext_us": 172800000000}],
        settle_at=t0,
    )
    _seed_part(
        db_path,
        "P-ALT",
        [{"seq": 10, "op_type_id": "OT-EX", "op_type_name": "电镀", "source": "external", "supplier_id": "SUP-ALT", "ext_us": 259200000000}],
        settle_at=t0,
    )
    _seed_part(
        db_path,
        "P-ALT2",
        [{"seq": 10, "op_type_id": "OT-EX", "op_type_name": "电镀", "source": "external", "supplier_id": "SUP-ALT2", "ext_us": 345600000000}],
        settle_at=t0,
    )

    # 同文件先停唯一可用旧商 SUP-OLD、再启两家新商 SUP-ALT / SUP-ALT2：按整份文件终态允许，且整份只结算一次。
    preview = _import_preview(
        app_client,
        "supplier",
        [("SUP-OLD", "停用"), ("SUP-ALT", "可用"), ("SUP-ALT2", "可用")],
        ("business_code", "status"),
    )
    assert preview["can_confirm"] is True, preview["rows"]
    ticks = iter([t1, t1 + timedelta(seconds=7), t1 + timedelta(seconds=14)])
    install_wall_clock(app_client.application, lambda: next(ticks))
    confirmed = _import_confirm(app_client, "supplier", preview)
    assert confirmed.status_code == 200, confirmed.get_data(as_text=True)

    old_part, old_ops = _part_stamps(db_path, "P-OLD")
    alt_part, _ = _part_stamps(db_path, "P-ALT")
    alt2_part, _ = _part_stamps(db_path, "P-ALT2")
    assert old_part["source_confirmed_at"] is None and old_ops[10]["supplier_id"] == "SUP-OLD"
    assert alt_part["hours_confirmed_at"] == confirmation_stamp(t1)
    assert alt2_part["hours_confirmed_at"] == confirmation_stamp(t1)
    assert next(ticks) == t1 + timedelta(seconds=7)

    # 同一文件仅改两家可用供应商的默认周期，不结算、不改章
    install_wall_clock(app_client.application, lambda: t2)
    days_preview = _import_preview(
        app_client,
        "supplier",
        [("SUP-ALT", "5"), ("SUP-ALT2", "6")],
        ("business_code", "default_days"),
    )
    assert days_preview["can_confirm"] is True
    assert _import_confirm(app_client, "supplier", days_preview).status_code == 200
    assert _part_stamps(db_path, "P-ALT")[0]["hours_confirmed_at"] == confirmation_stamp(t1)


def test_last_available_supplier_protection_on_single_update_and_delete(app_client, db_path):
    ot_ex = _create(app_client, "op_type", "OT-EX", label="热处理", fields={"category": "external"})
    sup_off = _create(app_client, "supplier", "SUP-OFF", fields={"default_days": 2, "status": "inactive"})

    # 原本 0 家可用时允许删除已停用供应商（只拦把可用数降为零的操作）
    resp = _delete(app_client, "supplier", sup_off)
    assert resp.status_code == 200, resp.get_data(as_text=True)

    sup_only = _create(app_client, "supplier", "SUP-ONLY", fields={"default_days": 2}, relationships={"op_type_refs": [ot_ex]})
    sup_off2 = _create(app_client, "supplier", "SUP-OFF2", fields={"default_days": 2, "status": "inactive"})

    # 唯一可用供应商不能改为停用、待复核或删除
    for status in ("inactive", "pending_review"):
        bad = _update(app_client, "supplier", sup_only, {"fields": {"status": status}})
        assert bad.status_code == 409, bad.get_data(as_text=True)
        err = bad.get_json()["error"]
        assert err["code"] == "constraint_conflict" and "可用供应商" in err["message"]

    # 删除：详情不给删并写明原因，这张写票也不放行删除；写锁内的终态复核见下方删除能力用例。
    only_ctx = _detail(app_client, "supplier", sup_only)["write_context"]
    assert _delete_policy(only_ctx) == (False, [LAST_AVAILABLE])
    assert _delete(app_client, "supplier", sup_only, context=only_ctx).status_code == 409

    # 停用态 SUP-OFF2 仍可改为待复核，不影响唯一可用 SUP-ONLY
    ok_off = _update(app_client, "supplier", sup_off2, {"fields": {"status": "pending_review"}})
    assert ok_off.status_code == 200, ok_off.get_data(as_text=True)

    # 并发写锁复核：打开 SUP-ONLY 详情时有备选 SUP-TWO，随后 SUP-TWO 先被删，再提交停用 SUP-ONLY 必须被写锁拒绝
    sup_two = _create(app_client, "supplier", "SUP-TWO", fields={"default_days": 3})
    stale_ctx = _detail(app_client, "supplier", sup_only)["write_context"]
    assert _delete(app_client, "supplier", sup_two).status_code == 200
    raced = _update(app_client, "supplier", sup_only, {"fields": {"status": "inactive"}}, context=stale_ctx)
    assert raced.status_code == 409 and raced.get_json()["error"]["code"] == "constraint_conflict"
    assert _detail(app_client, "supplier", sup_only)["status"] == "active"

    # 有两家可用时，物理删除仍保留既有引用拦截（详情策略禁删 + 批量删除预检报工序/外协组引用）
    _create(app_client, "supplier", "SUP-ALT", fields={"default_days": 3})
    _seed_part(
        db_path,
        "P-REF",
        [{"seq": 10, "op_type_id": "OT-EX", "op_type_name": "热处理", "source": "external", "supplier_id": "SUP-ONLY", "ext_us": 172800000000}],
        settle_at=datetime(2026, 11, 4, 9, 0, 0),
    )
    assert _detail(app_client, "supplier", sup_only)["write_context"]["capabilities"]["supplier.delete"] is False
    ref_preview = _bulk_delete_preview(app_client, "supplier", [sup_only])
    assert ref_preview["can_confirm"] is False
    assert "工序或外协组" in ref_preview["rows"][0]["errors"][0]["message"]


def test_last_available_supplier_protection_on_bulk_delete_and_file_import(app_client):
    sup_a = _create(app_client, "supplier", "SUP-A", fields={"default_days": 2})
    sup_b = _create(app_client, "supplier", "SUP-B", fields={"default_days": 3})
    sup_off = _create(app_client, "supplier", "SUP-OFF", fields={"default_days": 4, "status": "inactive"})

    # 1) 批量删除全厂全部可用供应商：预检拒绝全部可用行，已停用行不误报错；强行确认 409
    bulk_all = _bulk_delete_preview(app_client, "supplier", [sup_a, sup_b, sup_off])
    assert bulk_all["can_confirm"] is False
    by_code = {row["business_code"]: row for row in bulk_all["rows"]}
    assert by_code["SUP-A"]["result"] == "rejected" and by_code["SUP-B"]["result"] == "rejected"
    assert by_code["SUP-OFF"]["result"] == "delete"
    assert _bulk_delete_confirm(app_client, "supplier", bulk_all).status_code == 409

    # 2) 批量删除只删 SUP-A 时预检通过；但确认前 SUP-B 先被删除 -> 写锁重算拒绝，SUP-A 存活
    bulk_one = _bulk_delete_preview(app_client, "supplier", [sup_a])
    assert bulk_one["can_confirm"] is True
    assert _delete(app_client, "supplier", sup_b).status_code == 200
    raced_bulk = _bulk_delete_confirm(app_client, "supplier", bulk_one)
    assert raced_bulk.status_code == 409
    assert _detail(app_client, "supplier", sup_a)["status"] == "active"

    # 3) 文件导入同时停用全厂全部可用供应商（SUP-A、SUP-C）-> 预检拒绝，确认 409
    sup_c = _create(app_client, "supplier", "SUP-C", fields={"default_days": 2})
    imp_all_off = _import_preview(
        app_client,
        "supplier",
        [("SUP-A", "停用"), ("SUP-C", "待复核")],
        ("business_code", "status"),
    )
    assert imp_all_off["can_confirm"] is False
    assert all(row["result"] == "rejected" for row in imp_all_off["rows"])
    assert _import_confirm(app_client, "supplier", imp_all_off).status_code == 409

    # 4) 文件导入预检通过（仅停 SUP-A），但确认前 SUP-C 先被删 -> 写锁重算拒绝，SUP-A 保持可用
    imp_one_off = _import_preview(app_client, "supplier", [("SUP-A", "停用")], ("business_code", "status"))
    assert imp_one_off["can_confirm"] is True
    assert _delete(app_client, "supplier", sup_c).status_code == 200
    raced_imp = _import_confirm(app_client, "supplier", imp_one_off)
    assert raced_imp.status_code == 409
    assert _detail(app_client, "supplier", sup_a)["status"] == "active"

    # 5) 唯一可用 SUP-A：同文件先停 SUP-A + 新增默认可用 SUP-NEW -> 终态有可用商，允许；若新增停用则拒绝
    imp_bad_new = _import_preview(
        app_client,
        "supplier",
        [("SUP-A", "停用", "", ""), ("SUP-NEW-OFF", "停用", "新停用厂", "2")],
        ("business_code", "status", "label", "default_days"),
    )
    assert imp_bad_new["can_confirm"] is False

    imp_ok_new = _import_preview(
        app_client,
        "supplier",
        [("SUP-A", "停用", "", ""), ("SUP-NEW", "可用", "新可用厂", "2")],
        ("business_code", "status", "label", "default_days"),
    )
    assert imp_ok_new["can_confirm"] is True, imp_ok_new["rows"]
    assert _import_confirm(app_client, "supplier", imp_ok_new).status_code == 200
    assert _detail(app_client, "supplier", sup_a)["status"] == "inactive"


def test_supplier_delete_capability_on_list_and_detail_follows_the_command_final_state(app_client):
    sup_only = _create(app_client, "supplier", "SUP-ONLY", fields={"default_days": 2})
    _create(app_client, "supplier", "SUP-OFF", fields={"default_days": 2, "status": "inactive"})

    # 全厂只剩 SUP-ONLY 一家可用且没有引用：删掉它全厂就没有可用供应商，列表、列筛选列表与详情都不给删并写明原因；
    # 停用的 SUP-OFF 删掉不影响可用供应商，照样能删。
    assert _listed_policies(app_client) == {"SUP-ONLY": (False, [LAST_AVAILABLE]), "SUP-OFF": (True, [])}
    detail = _detail(app_client, "supplier", sup_only)["write_context"]
    assert _delete_policy(detail) == (False, [LAST_AVAILABLE]) and detail["capabilities"]["supplier.update"] is True

    # 再有一家可用：两家都能删。打开详情后另一家被停用，写锁内复核仍按终态拒绝删除。
    sup_two = _create(app_client, "supplier", "SUP-TWO", fields={"default_days": 3})
    assert _listed_policies(app_client) == {"SUP-ONLY": (True, []), "SUP-OFF": (True, []), "SUP-TWO": (True, [])}
    stale = _detail(app_client, "supplier", sup_only)["write_context"]
    assert _delete_policy(stale) == (True, [])
    assert _update(app_client, "supplier", sup_two, {"fields": {"status": "inactive"}}).status_code == 200
    raced = _delete(app_client, "supplier", sup_only, context=stale)
    error = raced.get_json()["error"]
    assert (raced.status_code, error["code"], error["message"]) == (409, "constraint_conflict", LAST_AVAILABLE)
    assert _detail(app_client, "supplier", sup_only)["status"] == "active"


def test_rejected_supplier_rows_no_longer_ask_for_extra_review(app_client):
    # 同一文件停用全厂仅有的两家可用供应商：两行都被整批终态判断拒绝。被拒的行不会写入，不再要求额外核对；
    # 只停一家时这一行照常要写，停用仍要额外核对。
    _create(app_client, "supplier", "SUP-A", fields={"default_days": 2})
    _create(app_client, "supplier", "SUP-B", fields={"default_days": 3})
    both_off = _import_preview(app_client, "supplier", [("SUP-A", "停用"), ("SUP-B", "停用")], ("business_code", "status"))
    assert (both_off["summary"]["update"], both_off["summary"]["rejected"], both_off["can_confirm"]) == (0, 2, False)
    assert [(row["result"], row["errors"][-1]["message"], row["requires_confirmation"]) for row in both_off["rows"]] == [
        ("rejected", LAST_AVAILABLE, False), ("rejected", LAST_AVAILABLE, False)]
    one_off = _import_preview(app_client, "supplier", [("SUP-A", "停用")], ("business_code", "status"))
    assert [(row["result"], row["requires_confirmation"]) for row in one_off["rows"]] == [("update", True)]
