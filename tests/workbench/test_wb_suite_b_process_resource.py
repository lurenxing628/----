"""Domain B 收口套件（工艺与资源主数据域）：覆盖工种/设备/人员/供应商/设备组/班次 CRUD 与幂等/并发防护、
供应商周期与最后可用保护、资源汇总/表格查询/Facets/关系分页与权限维护、资源及关系文件导入导出、
以及零件工艺新建/四阶段确认链（路线/来源/工时/外协组）/快照隔离与批量操作。"""

from __future__ import annotations

import csv
from contextlib import closing
from io import BytesIO, StringIO
from pathlib import Path
from typing import Any, Dict, List, Tuple

import pytest

from core.models.workbench_resource_file import column_label
from tests._support.schema_template import clone_schema_db
from tests._support.sqlite_connection import open_test_connection
from tests.workbench.wb_web_api_support import seeded_db_path as seeded_db_path
from tests.workbench.wb_web_api_support import seeded_env as seeded_env

API = "/api/workbench/v1"
STAMP = "2026-09-01 08:00:00"


@pytest.fixture(scope="module")
def seeded_db(tmp_path_factory: pytest.TempPathFactory) -> Tuple[Path, Tuple[()]]:
    path = clone_schema_db(tmp_path_factory.mktemp("seed") / "template.db")
    with closing(open_test_connection(str(path))) as conn:
        conn.execute("BEGIN")
        conn.execute(
            "INSERT INTO OpTypes(op_type_id, name, category, remark, created_at) VALUES "
            "('OT-IN', '车削', 'internal', '', ?), ('OT-EXT', '热处理', 'external', '', ?)",
            (STAMP, STAMP),
        )
        conn.execute(
            "INSERT INTO Operators(operator_id, name, status, max_concurrent_machines, remark, created_at, updated_at) "
            "VALUES ('O1', '王工', 'active', 1, '', ?, ?)",
            (STAMP, STAMP),
        )
        conn.execute(
            "INSERT INTO Machines(machine_id, name, category, status, remark, created_at, updated_at) "
            "VALUES ('M1', '数控车1', 'precision', 'active', '', ?, ?)",
            (STAMP, STAMP),
        )
        conn.execute("INSERT INTO MachineOpTypes(machine_id, op_type_id) VALUES ('M1', 'OT-IN')")
        conn.execute(
            "INSERT INTO OperatorMachine(id, operator_id, machine_id, skill_level, is_primary, created_at) "
            "VALUES (11, 'O1', 'M1', 'expert', 'yes', ?)",
            (STAMP,),
        )
        conn.execute(
            "INSERT INTO OperatorSkill(id, operator_id, op_type_id, skill_level, is_primary, created_at) "
            "VALUES (12, 'O1', 'OT-IN', 'normal', 'yes', ?)",
            (STAMP,),
        )
        conn.execute(
            "INSERT INTO Suppliers(supplier_id, name, default_ext_us, status, remark, created_at) VALUES "
            "('S1', '协力厂1', 259200000000, 'active', '', ?), "
            "('S2', '协力厂2', 172800000000, 'active', '', ?)",
            (STAMP, STAMP),
        )
        conn.execute(
            "INSERT INTO WorkbenchSupplierOpTypes(supplier_id, op_type_id) VALUES ('S1', 'OT-EXT'), ('S2', 'OT-EXT')"
        )
        conn.execute(
            "INSERT INTO Parts(part_no, part_name, route_raw, route_parsed, remark, "
            "route_confirmed_at, source_confirmed_at, hours_confirmed_at, created_at, updated_at) "
            "VALUES ('P1', '主轴', '1车削2热处理3热处理', 'yes', '', NULL, NULL, NULL, ?, ?)",
            (STAMP, STAMP),
        )
        conn.execute(
            "INSERT INTO ExternalGroups(group_id, part_no, start_seq, end_seq, merge_mode, total_us, supplier_id, remark, created_at) "
            "VALUES ('EG1', 'P1', 2, 3, 'merged', 259200000000, 'S1', '', ?)",
            (STAMP,),
        )
        conn.execute(
            "INSERT INTO PartOperations(id, part_no, seq, op_type_id, op_type_name, source, supplier_id, "
            "ext_us, ext_group_id, setup_us, unit_us, status, source_confirmed_at, hours_confirmed_at, created_at) VALUES "
            "(21, 'P1', 1, 'OT-IN', '车削', 'internal', NULL, NULL, NULL, 1800000000, 900000000, 'active', NULL, NULL, ?), "
            "(22, 'P1', 2, 'OT-EXT', '热处理', 'external', 'S1', 259200000000, 'EG1', NULL, NULL, 'active', NULL, NULL, ?), "
            "(23, 'P1', 3, 'OT-EXT', '热处理', 'external', 'S1', 259200000000, 'EG1', NULL, NULL, 'active', NULL, NULL, ?)",
            (STAMP, STAMP, STAMP),
        )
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


def _csv_bytes(headers: Tuple[str, ...], rows: List[List[Any]]) -> bytes:
    buf = StringIO()
    writer = csv.writer(buf)
    writer.writerow(headers)
    for row in rows:
        writer.writerow(row)
    return buf.getvalue().encode("utf-8-sig")


@pytest.mark.parametrize("kind", ("op_type", "machine", "operator", "supplier", "machine_group", "shift_profile"))
def test_resource_crud_stale_guard_replay_and_delete(env: Tuple[Any, Path], kind: str) -> None:
    client, _ = env
    listed = client.get(f"{API}/entities/{kind}")
    assert listed.status_code == 200, listed.get_json()
    create_token = listed.get_json()["data"]["create_context"]["write_token"]

    fields: Dict[str, Any] = {}
    if kind == "supplier":
        fields = {"default_days": 3}
    elif kind == "shift_profile":
        fields = {
            "anchor_date": "2026-09-01",
            "cycle_days": 1,
            "pattern": [
                {"day_offset": 0, "is_rest": False, "periods": [{"start": "08:00", "end": "16:00", "day_offset": 0}]}
            ],
        }
    create_body = {
        "request_key": f"wb-suite-b-res-create-{kind}",
        "write_token": create_token,
        "input": {"business_code": "NEW-" + kind[:4].upper(), "label": "Label-" + kind, "fields": fields},
    }
    created = client.post(f"{API}/entities/{kind}/create", json=create_body)
    assert created.status_code == 200, created.get_json()
    ref = created.get_json()["data"]["entity_ref"]

    # 幂等重放
    replay = client.post(f"{API}/entities/{kind}/create", json=create_body)
    assert replay.status_code == 200 and replay.get_json()["replayed"] is True

    # 更新与旧写票并发拒绝
    before = client.get(f"{API}/entities/{kind}/{ref}").get_json()["data"]
    upd = client.post(
        f"{API}/entities/{kind}/{ref}/update",
        json={
            "request_key": f"wb-suite-b-res-upd-{kind}",
            "write_token": before["write_context"]["write_token"],
            "input": {"label": "Updated"},
        },
    )
    assert upd.status_code == 200 and upd.get_json()["result"] == "committed"
    stale = client.post(
        f"{API}/entities/{kind}/{ref}/update",
        json={
            "request_key": f"wb-suite-b-res-stale-{kind}",
            "write_token": before["write_context"]["write_token"],
            "input": {"label": "Stale"},
        },
    )
    assert stale.status_code == 409 and stale.get_json()["committed"] is False

    # 删除与非法 ref 404
    fresh_token = client.get(f"{API}/entities/{kind}/{ref}").get_json()["data"]["write_context"]["write_token"]
    deleted = client.post(
        f"{API}/entities/{kind}/{ref}/delete",
        json={"request_key": f"wb-suite-b-res-del-{kind}", "write_token": fresh_token, "input": {}},
    )
    assert deleted.status_code == 200 and deleted.get_json()["result"] == "committed"
    assert client.get(f"{API}/entities/{kind}/{ref}").status_code == 404
    bad_ref = client.get(f"{API}/entities/{kind}/{'z' * 48}")
    assert bad_ref.status_code == 404 and bad_ref.get_json()["error"]["code"] == "entity_not_found"


def test_supplier_bounds_last_active_guard_and_resource_summary(env: Tuple[Any, Path]) -> None:
    client, db_path = env
    # 供应商默认周期边界 (0, 36500] 准入
    s2_ref = _ref(db_path, "supplier", "S2")
    for idx, bad_days in enumerate((0, -2, 36500.5, True, "3")):
        token = client.get(f"{API}/entities/supplier/{s2_ref}").get_json()["data"]["write_context"]["write_token"]
        resp = client.post(
            f"{API}/entities/supplier/{s2_ref}/update",
            json={
                "request_key": f"wb-suite-b-sup-bad-{idx:02d}",
                "write_token": token,
                "input": {"fields": {"default_days": bad_days}},
            },
        )
        assert resp.status_code == 422 and resp.get_json()["error"]["code"] == "invalid_input"

    # 停用 S2 成功，但试图再停用最后一家可用供应商 S1 时必须被拦截
    before_sup = client.get(f"{API}/resources/summary").get_json()["data"]["metrics"]["groups"]["supplier"]["counts"]
    assert (before_sup["active"], before_sup["inactive"]) == (2, 0)
    s2_tok = client.get(f"{API}/entities/supplier/{s2_ref}").get_json()["data"]["write_context"]["write_token"]
    dis_s2 = client.post(
        f"{API}/entities/supplier/{s2_ref}/update",
        json={
            "request_key": "wb-suite-b-sup-disable-s2",
            "write_token": s2_tok,
            "input": {"fields": {"status": "inactive"}},
        },
    )
    assert dis_s2.status_code == 200, dis_s2.get_json()
    s1_ref = _ref(db_path, "supplier", "S1")
    s1_tok = client.get(f"{API}/entities/supplier/{s1_ref}").get_json()["data"]["write_context"]["write_token"]
    dis_s1 = client.post(
        f"{API}/entities/supplier/{s1_ref}/update",
        json={
            "request_key": "wb-suite-b-sup-disable-s1",
            "write_token": s1_tok,
            "input": {"fields": {"status": "inactive"}},
        },
    )
    assert dis_s1.status_code in (409, 422) and dis_s1.get_json()["ok"] is False

    # M07：停用班次与在岗人员双向准入（班次有在岗人员引用拒停用，请假后可停用，停用班次人员经表单或文件导入复岗均拦截）
    sh_list = client.get(f"{API}/entities/shift_profile").get_json()["data"]
    sh_created = client.post(
        f"{API}/entities/shift_profile/create",
        json={
            "request_key": "wb-m07-shift-create",
            "write_token": sh_list["create_context"]["write_token"],
            "input": {
                "business_code": "SH-M07",
                "label": "白班M07",
                "fields": {
                    "anchor_date": "2026-09-01",
                    "cycle_days": 1,
                    "pattern": [
                        {
                            "day_offset": 0,
                            "is_rest": False,
                            "periods": [{"start": "08:00", "end": "16:00", "day_offset": 0}],
                        }
                    ],
                },
            },
        },
    )
    assert sh_created.status_code == 200, sh_created.get_json()
    sh_ref = sh_created.get_json()["data"]["entity_ref"]
    o1_ref = _ref(db_path, "operator", "O1")
    o1_tok = client.get(f"{API}/entities/operator/{o1_ref}").get_json()["data"]["write_context"]["write_token"]
    assert (
        client.post(
            f"{API}/entities/operator/{o1_ref}/update",
            json={
                "request_key": "wb-m07-op-bind-shift",
                "write_token": o1_tok,
                "input": {"relationships": {"shift_profile_ref": sh_ref}},
            },
        ).status_code
        == 200
    )
    # 1) 在岗人员引用该班次时，停用班次被 409 拦截
    sh_tok = client.get(f"{API}/entities/shift_profile/{sh_ref}").get_json()["data"]["write_context"]["write_token"]
    dis_blocked = client.post(
        f"{API}/entities/shift_profile/{sh_ref}/update",
        json={
            "request_key": "wb-m07-shift-disable-blocked",
            "write_token": sh_tok,
            "input": {"fields": {"status": "inactive"}},
        },
    )
    assert dis_blocked.status_code == 409 and dis_blocked.get_json()["error"]["code"] == "constraint_conflict"
    # 2) 人员请假后允许停用该班次，但删除仍因历史绑定被拦截
    o1_tok = client.get(f"{API}/entities/operator/{o1_ref}").get_json()["data"]["write_context"]["write_token"]
    assert (
        client.post(
            f"{API}/entities/operator/{o1_ref}/update",
            json={
                "request_key": "wb-m07-op-leave-01",
                "write_token": o1_tok,
                "input": {"fields": {"status": "leave"}},
            },
        ).status_code
        == 200
    )
    sh_tok = client.get(f"{API}/entities/shift_profile/{sh_ref}").get_json()["data"]["write_context"]["write_token"]
    assert (
        client.post(
            f"{API}/entities/shift_profile/{sh_ref}/update",
            json={
                "request_key": "wb-m07-shift-disable-ok",
                "write_token": sh_tok,
                "input": {"fields": {"status": "inactive"}},
            },
        ).status_code
        == 200
    )
    sh_tok = client.get(f"{API}/entities/shift_profile/{sh_ref}").get_json()["data"]["write_context"]["write_token"]
    assert (
        client.post(
            f"{API}/entities/shift_profile/{sh_ref}/delete",
            json={"request_key": "wb-m07-shift-del-blocked", "write_token": sh_tok, "input": {}},
        ).status_code
        == 409
    )
    # 3) 表单复岗沿用已停用班次被 409 拦截；文件导入复岗沿用已停用班次在预检行被拒；清除班次后复岗成功
    o1_tok = client.get(f"{API}/entities/operator/{o1_ref}").get_json()["data"]["write_context"]["write_token"]
    re_blocked = client.post(
        f"{API}/entities/operator/{o1_ref}/update",
        json={
            "request_key": "wb-m07-op-reactivate-blocked",
            "write_token": o1_tok,
            "input": {"fields": {"status": "active"}},
        },
    )
    assert re_blocked.status_code == 409 and re_blocked.get_json()["error"]["code"] == "constraint_conflict"
    op_csv = _csv_bytes(
        (column_label("operator", "business_code"), column_label("operator", "status")),
        [["O1", "在岗"]],
    )
    op_prev = client.post(
        f"{API}/imports/operator/preview",
        data={"file": (BytesIO(op_csv), "op.csv"), "format": "csv", "mode": "upsert"},
        content_type="multipart/form-data",
    ).get_json()["data"]
    assert op_prev["can_confirm"] is False
    assert any(err["field"] == "shift_profile_code" for err in op_prev["rows"][0]["errors"])
    o1_tok = client.get(f"{API}/entities/operator/{o1_ref}").get_json()["data"]["write_context"]["write_token"]
    assert (
        client.post(
            f"{API}/entities/operator/{o1_ref}/update",
            json={
                "request_key": "wb-m07-op-reactivate-clear-shift",
                "write_token": o1_tok,
                "input": {"fields": {"status": "active"}, "relationships": {"shift_profile_ref": None}},
            },
        ).status_code
        == 200
    )

    # 资源汇总与关系分页查询
    summary = client.get(f"{API}/resources/summary")
    assert summary.status_code == 200 and summary.get_json()["ok"] is True
    sup_counts = summary.get_json()["data"]["metrics"]["groups"]["supplier"]["counts"]
    assert (sup_counts["active"], sup_counts["inactive"]) == (1, 1)
    ot_ref = _ref(db_path, "op_type", "OT-IN")
    rel = client.get(f"{API}/entities/op_type/{ot_ref}/relations", query_string={"relation": "operators"})
    assert rel.status_code == 200 and len(rel.get_json()["data"]["entities"]) == 1

    # 资源表格 query / facets
    q = client.post(f"{API}/entities/machine/query", json={"query": "M1"})
    assert q.status_code == 200 and q.get_json()["data"]["page"]["total"] == 1
    snap = q.get_json()["meta"]["snapshot_ref"]
    f = client.post(
        f"{API}/entities/machine/facets", json={"scope": {"query": "M1", "snapshot_ref": snap}, "column": "status"}
    )
    assert f.status_code == 200 and f.get_json()["ok"] is True


def test_resource_and_relation_csv_import_export_roundtrip(env: Tuple[Any, Path]) -> None:
    client, _ = env
    # 1) 英文列名被拒，中文列名正常预览与确认落库
    bad_csv = _csv_bytes(("business_code", "label", "category"), [["OT-BAD", "非法列名", "自制"]])
    bad_prev = client.post(
        f"{API}/imports/op_type/preview",
        data={"file": (BytesIO(bad_csv), "bad.csv"), "format": "csv", "mode": "upsert", "category": "internal"},
        content_type="multipart/form-data",
    )
    assert bad_prev.status_code in (400, 422) or bad_prev.get_json()["data"]["can_confirm"] is False

    headers = tuple(column_label("op_type", k) for k in ("business_code", "label", "category"))
    ok_csv = _csv_bytes(headers, [["OT-MILL", "铣削", "自制"]])
    prev = client.post(
        f"{API}/imports/op_type/preview",
        data={"file": (BytesIO(ok_csv), "ok.csv"), "format": "csv", "mode": "upsert", "category": "internal"},
        content_type="multipart/form-data",
    )
    assert prev.status_code == 200, prev.get_json()
    pdata = prev.get_json()["data"]
    assert pdata["can_confirm"] is True
    conf = client.post(
        f"{API}/imports/op_type/confirm",
        json={
            "request_key": "wb-suite-b-ot-import-0001",
            "write_token": pdata["write_context"]["write_token"],
            "input": {"preview_ref": pdata["preview_ref"]},
        },
    )
    assert conf.status_code == 200, conf.get_json()

    # 导出预检与下载
    ot_list = client.get(f"{API}/entities/op_type", query_string={"category": "internal"}).get_json()
    exp_prev = client.post(
        f"{API}/exports/op_type/preview",
        json={"selection": "all", "scope": {"category": "internal"}, "snapshot_ref": ot_list["meta"]["snapshot_ref"]},
    )
    assert exp_prev.status_code == 200, exp_prev.get_json()
    exp_ref = exp_prev.get_json()["data"]["export_ref"]
    exp_dl = client.get(f"{API}/exports/op_type", query_string={"export_ref": exp_ref, "format": "csv"})
    assert exp_dl.status_code == 200 and "OT-MILL" in exp_dl.data.decode("utf-8-sig")

    # 2) 关系文件（operator_machine）模板与导出闭环
    tpl = client.get(f"{API}/relation-files/operator_machine/template", query_string={"format": "csv"})
    assert tpl.status_code == 200 and len(tpl.data) > 20
    op_list = client.get(f"{API}/entities/operator", query_string={"query": "O1"}).get_json()
    rel_prev = client.post(
        f"{API}/relation-files/operator_machine/export-preview",
        json={"selection": "filtered", "scope": {"query": "O1"}, "snapshot_ref": op_list["meta"]["snapshot_ref"]},
    )
    assert rel_prev.status_code == 200, rel_prev.get_json()
    rel_dl = client.get(
        f"{API}/relation-files/operator_machine/export",
        query_string={"export_ref": rel_prev.get_json()["data"]["export_ref"], "format": "csv"},
    )
    assert rel_dl.status_code == 200 and "O1" in rel_dl.data.decode("utf-8-sig")


def test_process_part_four_stage_confirm_snapshot_isolation_and_bulk_ops(env: Tuple[Any, Path]) -> None:
    client, db_path = env
    p1_ref = _ref(db_path, "part", "P1")

    def _pdetail(ref: str) -> Dict[str, Any]:
        r = client.get(f"{API}/entities/part/{ref}")
        assert r.status_code == 200, r.get_json()
        return r.get_json()

    def _stage_preview(action: str, payload: Dict[str, Any], snap: str) -> Any:
        return client.post(
            f"{API}/process/{p1_ref}/stage-preview",
            json={"action": action, "input": payload, "snapshot_ref": snap},
        )

    def _stage_confirm(action: str, payload: Dict[str, Any], token: str, key: str) -> Any:
        return client.post(
            f"{API}/process/{p1_ref}/{action}",
            json={"request_key": key, "write_token": token, "input": payload},
        )

    # 1) 阶段一：路线确认（route-preview → route_confirm）
    d1 = _pdetail(p1_ref)
    route_payload = {"mode": "text", "route_raw": "1车削2热处理3热处理"}
    rprev = client.post(
        f"{API}/process/{p1_ref}/route-preview",
        json={**route_payload, "snapshot_ref": d1["meta"]["snapshot_ref"]},
    )
    assert rprev.status_code == 200, rprev.get_json()
    rconf = _stage_confirm(
        "route_confirm",
        {"route": route_payload, "discard_group_refs": []},
        rprev.get_json()["data"]["write_context"]["write_token"],
        "wb-suite-b-route-confirm-1",
    )
    assert rconf.status_code == 200, rconf.get_json()

    # 2) 工艺读快照不受机台/人员更名影响，随后完成阶段二（source_confirm）
    d2 = _pdetail(p1_ref)
    snap2 = d2["meta"]["snapshot_ref"]
    with closing(open_test_connection(str(db_path))) as conn:
        conn.execute("UPDATE Machines SET name='更名机台' WHERE machine_id='M1'")
        conn.execute("UPDATE Operators SET name='更名人员' WHERE operator_id='O1'")
        conn.commit()
    reread = client.get(f"{API}/entities/part/{p1_ref}", query_string={"snapshot_ref": snap2})
    assert reread.status_code == 200 and reread.get_json()["meta"]["snapshot_ref"] == snap2

    src_ops = [
        {"ref": op["ref"], "source": op["source"], "op_type_ref": op["op_type_ref"], "supplier_ref": op["supplier_ref"]}
        for op in d2["data"]["operations"]
        if op["status"] == "active"
    ]
    src_payload = {"operations": src_ops, "discard_group_refs": []}
    sprev = _stage_preview("source_confirm", src_payload, snap2)
    assert sprev.status_code == 200, sprev.get_json()
    sconf = _stage_confirm(
        "source_confirm",
        src_payload,
        sprev.get_json()["data"]["write_context"]["write_token"],
        "wb-suite-b-source-confirm-1",
    )
    assert sconf.status_code == 200, sconf.get_json()

    # 3) 阶段三：工时确认（hours_confirm）与阶段四：外协组确认（groups_confirm）
    d3 = _pdetail(p1_ref)["data"]
    hours_payload = {
        "operations": [
            {"ref": op["ref"], "setup_hours": op["setup_hours"], "unit_hours": op["unit_hours"]}
            if op["source"] == "internal"
            else {"ref": op["ref"], "external_days": op["external_days"]}
            for op in d3["operations"]
            if op["status"] == "active"
        ],
        "groups": [
            {"ref": g["ref"], "total_days": g["total_days"]}
            for g in d3["external_groups"]
            if g["merge_mode"] == "merged"
        ],
    }
    hconf = _stage_confirm(
        "hours_confirm", hours_payload, d3["write_context"]["write_token"], "wb-suite-b-hours-confirm-1"
    )
    assert hconf.status_code == 200, hconf.get_json()

    d4 = _pdetail(p1_ref)
    ext_ops = [op for op in d4["data"]["operations"] if op["status"] == "active" and op["source"] == "external"]
    # M06：单工序伪 merged 组被 422 拒收
    bad_single_grp = _stage_preview(
        "groups_confirm",
        {
            "groups": [
                {
                    "ref": d4["data"]["external_groups"][0]["ref"],
                    "operation_refs": [ext_ops[0]["ref"]],
                    "supplier_ref": ext_ops[0]["supplier_ref"],
                    "total_days": 5.5,
                }
            ],
            "discard_group_refs": [],
        },
        d4["meta"]["snapshot_ref"],
    )
    assert bad_single_grp.status_code == 422 and bad_single_grp.get_json()["error"]["code"] == "invalid_input"

    grp_payload = {
        "groups": [
            {
                "ref": d4["data"]["external_groups"][0]["ref"],
                "operation_refs": [op["ref"] for op in ext_ops],
                "supplier_ref": ext_ops[0]["supplier_ref"],
                "total_days": 5.5,
            }
        ],
        "discard_group_refs": [],
    }
    gprev = _stage_preview("groups_confirm", grp_payload, d4["meta"]["snapshot_ref"])
    assert gprev.status_code == 200, gprev.get_json()
    gconf = _stage_confirm(
        "groups_confirm",
        grp_payload,
        gprev.get_json()["data"]["write_context"]["write_token"],
        "wb-suite-b-groups-confirm-1",
    )
    assert gconf.status_code == 200, gconf.get_json()
    assert _pdetail(p1_ref)["data"]["external_groups"][0]["total_days"] == 5.5

    # B06：两用工种切源清工时、纯整段换商保周期、改绑工种触发 affected 解组并按新工种规划默认合并段
    with closing(open_test_connection(str(db_path))) as conn:
        conn.execute(
            "INSERT INTO OpTypes(op_type_id, name, category, remark, created_at) VALUES "
            "('OT-BOTH', '两用加工', 'both', '', ?), ('OT-EXT2', '电镀', 'external', '', ?)",
            (STAMP, STAMP),
        )
        conn.execute("INSERT INTO WorkbenchOpTypePolicies(op_type_id, default_merge_mode) VALUES ('OT-EXT2', 'merged')")
        conn.execute(
            "INSERT INTO WorkbenchSupplierOpTypes(supplier_id, op_type_id) VALUES "
            "('S1', 'OT-BOTH'), ('S2', 'OT-BOTH'), ('S1', 'OT-EXT2'), ('S2', 'OT-EXT2')"
        )
        conn.commit()
    s2_ref = _ref(db_path, "supplier", "S2")
    both_ref = _ref(db_path, "op_type", "OT-BOTH")
    ext2_ref = _ref(db_path, "op_type", "OT-EXT2")

    # 1) 纯整段换供应商（S1 -> S2）：保留原外协组引用、组头/成员均换为 S2、保 5.5 天总周期与原 ext_us
    d_swap = _pdetail(p1_ref)
    orig_group_ref = d_swap["data"]["external_groups"][0]["ref"]
    swap_ops = [
        {
            "ref": op["ref"],
            "source": op["source"],
            "op_type_ref": op["op_type_ref"],
            "supplier_ref": s2_ref if op["source"] == "external" else None,
        }
        for op in d_swap["data"]["operations"]
        if op["status"] == "active"
    ]
    swap_prev = _stage_preview(
        "source_confirm", {"operations": swap_ops, "discard_group_refs": []}, d_swap["meta"]["snapshot_ref"]
    ).get_json()["data"]
    assert swap_prev["affected_groups"] == []
    assert (
        _stage_confirm(
            "source_confirm",
            {"operations": swap_ops, "discard_group_refs": []},
            swap_prev["write_context"]["write_token"],
            "wb-b06-swap-supplier",
        ).status_code
        == 200
    )
    d_rebind = _pdetail(p1_ref)
    after_swap = d_rebind["data"]
    assert len(after_swap["external_groups"]) == 1
    swap_grp = after_swap["external_groups"][0]
    assert (swap_grp["ref"], swap_grp["supplier_ref"], swap_grp["total_days"]) == (orig_group_ref, s2_ref, 5.5)
    assert [
        (op["sequence"], op["supplier_ref"], op["external_group_ref"])
        for op in after_swap["operations"]
        if op["status"] == "active" and op["source"] == "external"
    ] == [(2, s2_ref, orig_group_ref), (3, s2_ref, orig_group_ref)]
    with closing(open_test_connection(str(db_path))) as conn:
        assert conn.execute("SELECT ext_us FROM PartOperations WHERE id=22").fetchone()[0] == 259200000000

    # 2) 改绑合并组内两道外协工序为 OT-EXT2（默认合并）：触发 affected 解组并同时规划新默认合并段，且清空两道原 ext_us
    rebind_ops = [
        {
            "ref": op["ref"],
            "source": op["source"],
            "op_type_ref": ext2_ref if op["source"] == "external" else both_ref,
            "supplier_ref": s2_ref if op["source"] == "external" else None,
        }
        for op in after_swap["operations"]
        if op["status"] == "active"
    ]
    rebind_prev = _stage_preview(
        "source_confirm", {"operations": rebind_ops, "discard_group_refs": []}, d_rebind["meta"]["snapshot_ref"]
    ).get_json()["data"]
    assert len(rebind_prev["affected_groups"]) == 1 and len(rebind_prev["created_groups"]) == 1
    discard_refs = [g["ref"] for g in rebind_prev["affected_groups"]]
    assert (
        _stage_confirm(
            "source_confirm",
            {"operations": rebind_ops, "discard_group_refs": discard_refs},
            rebind_prev["write_context"]["write_token"],
            "wb-b06-rebind-op-type",
        ).status_code
        == 200
    )
    d_hours = _pdetail(p1_ref)["data"]
    assert len(d_hours["external_groups"]) == 1
    new_grp = d_hours["external_groups"][0]
    assert new_grp["ref"] != orig_group_ref and (new_grp["supplier_ref"], new_grp["total_days"]) == (s2_ref, 2.0)
    assert [
        (op["sequence"], op["external_group_ref"])
        for op in d_hours["operations"]
        if op["status"] == "active" and op["source"] == "external"
    ] == [(2, new_grp["ref"]), (3, new_grp["ref"])]
    with closing(open_test_connection(str(db_path))) as conn:
        # 序 1 改绑为两用自制、序 2/3 改绑为电镀：旧工时与两道旧逐序外协周期全部清零
        rows = {
            r[0]: (r[1], r[2], r[3])
            for r in conn.execute("SELECT id, setup_us, unit_us, ext_us FROM PartOperations WHERE id IN (21,22,23)")
        }
        assert rows == {21: (None, None, None), 22: (None, None, None), 23: (None, None, None)}
    assert (
        _stage_confirm(
            "hours_confirm",
            {
                "operations": [
                    {"ref": op["ref"], "setup_hours": 0.5, "unit_hours": 0.25}
                    if op["source"] == "internal"
                    else {"ref": op["ref"], "external_days": op["external_days"]}
                    for op in d_hours["operations"]
                    if op["status"] == "active"
                ],
                "groups": [
                    {"ref": g["ref"], "total_days": g["total_days"]}
                    for g in d_hours["external_groups"]
                    if g["merge_mode"] == "merged"
                ],
            },
            d_hours["write_context"]["write_token"],
            "wb-b06-fill-dual-internal-hours",
        ).status_code
        == 200
    )
    d_switch = _pdetail(p1_ref)
    switch_ops = [
        {"ref": op["ref"], "source": "external", "op_type_ref": op["op_type_ref"], "supplier_ref": s2_ref}
        for op in d_switch["data"]["operations"]
        if op["status"] == "active"
    ]
    switch_prev = _stage_preview(
        "source_confirm", {"operations": switch_ops, "discard_group_refs": []}, d_switch["meta"]["snapshot_ref"]
    ).get_json()["data"]
    assert (
        _stage_confirm(
            "source_confirm",
            {"operations": switch_ops, "discard_group_refs": []},
            switch_prev["write_context"]["write_token"],
            "wb-b06-dual-switch-source",
        ).status_code
        == 200
    )
    with closing(open_test_connection(str(db_path))) as conn:
        assert tuple(conn.execute("SELECT setup_us, unit_us, ext_us FROM PartOperations WHERE id=21").fetchone()) == (
            None,
            None,
            None,
        )

    # 4) 零件集合新建、Facets、批量删除预检与确认
    plist = client.get(f"{API}/entities/part").get_json()
    pcreate = client.post(
        f"{API}/process/parts/create",
        json={
            "request_key": "wb-suite-b-part-create-01",
            "write_token": plist["data"]["create_context"]["write_token"],
            "input": {"business_code": "P-NEW", "label": "法兰盘", "route_raw": "车削", "remark": "created"},
        },
    )
    assert pcreate.status_code == 200, pcreate.get_json()
    pnew_ref = pcreate.get_json()["data"]["entity_ref"]

    facet = client.get(f"{API}/process-table/facets/business_code")
    assert facet.status_code == 200 and facet.get_json()["ok"] is True

    after_list = client.get(f"{API}/entities/part").get_json()
    del_prev = client.post(
        f"{API}/process/parts/bulk-preview",
        json={
            "refs": [pnew_ref],
            "snapshot_ref": after_list["meta"]["snapshot_ref"],
            "scope": {},
        },
    )
    assert del_prev.status_code == 200, del_prev.get_json()
    dp = del_prev.get_json()["data"]
    assert dp["can_confirm"] is True
    del_conf = client.post(
        f"{API}/process/parts/bulk-confirm",
        json={
            "request_key": "wb-suite-b-part-del-0001",
            "write_token": dp["write_context"]["write_token"],
            "input": {"preview_ref": dp["preview_ref"]},
        },
    )
    assert del_conf.status_code == 200, del_conf.get_json()
    assert client.get(f"{API}/entities/part/{pnew_ref}").status_code == 404


def test_resource_and_relation_search_unicode_casefold(env: Tuple[Any, Path]) -> None:
    """W5B：资源列表与工种关系分页搜索统一走 aps_casefold，Φ120 与 φ120 互相命中。"""
    client, db_path = env
    with closing(open_test_connection(str(db_path))) as conn:
        conn.execute("UPDATE Machines SET name='数控车Φ120' WHERE machine_id='M1'")
        conn.commit()
    ot_ref = _ref(db_path, "op_type", "OT-IN")
    res_q = client.post(f"{API}/entities/machine/query", json={"query": "φ120"})
    assert res_q.status_code == 200 and res_q.get_json()["data"]["page"]["total"] == 1
    rel_q = client.get(
        f"{API}/entities/op_type/{ot_ref}/relations", query_string={"relation": "machines", "query": "φ120"}
    )
    assert rel_q.status_code == 200 and rel_q.get_json()["data"]["page"]["total"] == 1
