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
        conn.execute("INSERT INTO WorkbenchOpTypePolicies(op_type_id, default_merge_mode) VALUES ('OT-EXT', 'merged')")
        conn.execute(
            "INSERT INTO WorkbenchSupplierOpTypes(supplier_id, op_type_id) VALUES ('S1', 'OT-EXT'), ('S2', 'OT-EXT')"
        )
        conn.execute(
            "INSERT INTO Parts(part_no, part_name, route_raw, route_parsed, remark, "
            "route_confirmed_at, source_confirmed_at, hours_confirmed_at, created_at, updated_at) "
            "VALUES ('P1', '主轴', '', 'no', '', NULL, NULL, NULL, ?, ?)",
            (STAMP, STAMP),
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
def test_resource_crud_stale_guard_and_delete(env: Tuple[Any, Path], kind: str) -> None:
    client, _ = env
    listed = client.get(f"{API}/entities/{kind}")
    assert listed.status_code == 200, listed.get_json()
    assert listed.get_json()["data"]["capabilities"].get(f"{kind}.create") is True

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
        "input": {"business_code": "NEW-" + kind[:4].upper(), "label": "Label-" + kind, "fields": fields},
    }
    created = client.post(f"{API}/entities/{kind}/create", json=create_body)
    assert created.status_code == 200, created.get_json()
    ref = created.get_json()["data"]["entity_ref"]

    # 更新与旧 revision 并发拒绝
    before = client.get(f"{API}/entities/{kind}/{ref}").get_json()["data"]
    upd = client.post(
        f"{API}/entities/{kind}/{ref}/update",
        json={
            "request_key": f"wb-suite-b-res-upd-{kind}",
            "input": {"expected_revision": before["revision"], "label": "Updated"},
        },
    )
    assert upd.status_code == 200 and upd.get_json()["result"] == "committed"
    stale = client.post(
        f"{API}/entities/{kind}/{ref}/update",
        json={
            "request_key": f"wb-suite-b-res-stale-{kind}",
            "input": {"expected_revision": before["revision"], "label": "Stale"},
        },
    )
    assert stale.status_code == 409 and stale.get_json()["committed"] is False

    # 删除与非法 ref 404
    fresh_rev = client.get(f"{API}/entities/{kind}/{ref}").get_json()["data"]["revision"]
    deleted = client.post(
        f"{API}/entities/{kind}/{ref}/delete",
        json={"request_key": f"wb-suite-b-res-del-{kind}", "input": {"expected_revision": fresh_rev}},
    )
    assert deleted.status_code == 200 and deleted.get_json()["result"] == "committed"
    assert client.get(f"{API}/entities/{kind}/{ref}").status_code == 404
    bad_ref = client.get(f"{API}/entities/{kind}/{'z' * 48}")
    assert bad_ref.status_code == 404 and bad_ref.get_json()["error"]["code"] == "entity_not_found"


def test_resource_delete_eligibility_reconciles_downtime_and_operator_calendar(env: Tuple[Any, Path]) -> None:
    """N04：同页存在停机/个人日历依赖与零引用资源并列时，列表、详情删除能力与真实删除命令裁决一致。"""
    client, db_path = env

    # 1) 同页两台新建设备：M-BUSY-DT 建停机，M-FREE-DT 零引用（同时同页还有已挂工种与授权的 M1）
    m_busy_ref = client.post(
        f"{API}/entities/machine/create",
        json={
            "request_key": "n04-test-create-m-busy-01",
            "input": {"business_code": "M-BUSY-DT", "label": "有停机车床", "fields": {}},
        },
    ).get_json()["data"]["entity_ref"]
    m_free_ref = client.post(
        f"{API}/entities/machine/create",
        json={
            "request_key": "n04-test-create-m-free-01",
            "input": {"business_code": "M-FREE-DT", "label": "零引用车床", "fields": {}},
        },
    ).get_json()["data"]["entity_ref"]
    m_busy_rev_before = client.get(f"{API}/entities/machine/{m_busy_ref}").get_json()["data"]["revision"]
    m_busy_upd = client.post(
        f"{API}/entities/machine/{m_busy_ref}/update",
        json={
            "request_key": "n04-test-upd-m-busy-rev-01",
            "input": {"expected_revision": m_busy_rev_before, "fields": {"remark": "推进版本供旧版拒绝校验"}},
        },
    )
    assert m_busy_upd.status_code == 200 and m_busy_upd.get_json()["result"] == "committed"
    dt_created = client.post(
        f"{API}/entities/machine/{m_busy_ref}/downtimes/create",
        json={
            "request_key": "n04-test-create-downtime-01",
            "input": {
                "start_time": "2026-10-10T08:00:00",
                "end_time": "2026-10-10T10:00:00",
                "reason_code": "maintenance",
                "reason_detail": "计划保养",
            },
        },
    )
    assert dt_created.status_code == 200, dt_created.get_json()

    m_list = {row["business_code"]: row for row in client.get(f"{API}/entities/machine").get_json()["data"]["entities"]}
    assert {"M1", "M-BUSY-DT", "M-FREE-DT"} <= set(m_list)
    for code, expected_deletable in (("M1", False), ("M-BUSY-DT", False), ("M-FREE-DT", True)):
        ref = m_list[code]["ref"]
        detail = client.get(f"{API}/entities/machine/{ref}").get_json()["data"]
        assert m_list[code]["capabilities"]["machine.delete"] is expected_deletable
        assert detail["capabilities"]["machine.delete"] is expected_deletable
        assert m_list[code]["relationships"]["counts"] == detail["relationships"]["counts"]
    assert m_list["M-BUSY-DT"]["relationships"]["counts"]["MachineDowntimes.machine_id"] == 1
    assert m_list["M-FREE-DT"]["relationships"]["counts"]["MachineDowntimes.machine_id"] == 0

    # 有停机依赖：旧 revision 被 409 stale_write 拒绝、当前 revision 无 delete 能力被 409 拒绝、批量删预检拒绝 M-BUSY-DT 放行 M-FREE-DT；零引用真删除 200
    m_busy_stale = client.post(
        f"{API}/entities/machine/{m_busy_ref}/delete",
        json={"request_key": "n04-test-del-m-busy-stale-01", "input": {"expected_revision": m_busy_rev_before}},
    )
    assert m_busy_stale.status_code == 409 and m_busy_stale.get_json()["error"]["code"] == "stale_write"
    m_busy_rev = client.get(f"{API}/entities/machine/{m_busy_ref}").get_json()["data"]["revision"]
    m_busy_del = client.post(
        f"{API}/entities/machine/{m_busy_ref}/delete",
        json={"request_key": "n04-test-del-m-busy-cur-01", "input": {"expected_revision": m_busy_rev}},
    )
    assert m_busy_del.status_code == 409 and m_busy_del.get_json()["committed"] is False
    m_bulk = client.post(
        f"{API}/entities/machine/bulk-preview",
        json={"action": "delete", "refs": [m_busy_ref, m_free_ref], "scope": {}},
    ).get_json()["data"]
    m_bulk_by_code = {row["business_code"]: row for row in m_bulk["rows"]}
    assert m_bulk["can_confirm"] is False
    assert m_bulk_by_code["M-BUSY-DT"]["result"] == "rejected" and m_bulk_by_code["M-BUSY-DT"]["errors"]
    assert m_bulk_by_code["M-FREE-DT"]["result"] == "delete" and not m_bulk_by_code["M-FREE-DT"]["errors"]
    m_free_rev = client.get(f"{API}/entities/machine/{m_free_ref}").get_json()["data"]["revision"]
    m_free_del = client.post(
        f"{API}/entities/machine/{m_free_ref}/delete",
        json={"request_key": "n04-test-del-m-free-ok-01", "input": {"expected_revision": m_free_rev}},
    )
    assert m_free_del.status_code == 200 and m_free_del.get_json()["result"] == "committed"

    # 2) 同页两名新建人员：O-BUSY-CAL 建个人日历，O-FREE-CAL 零引用（同时同页还有已挂技能与授权的 O1）
    o_busy_ref = client.post(
        f"{API}/entities/operator/create",
        json={
            "request_key": "n04-test-create-o-busy-01",
            "input": {"business_code": "O-BUSY-CAL", "label": "有日历员", "fields": {}},
        },
    ).get_json()["data"]["entity_ref"]
    o_free_ref = client.post(
        f"{API}/entities/operator/create",
        json={
            "request_key": "n04-test-create-o-free-01",
            "input": {"business_code": "O-FREE-CAL", "label": "零引用员", "fields": {}},
        },
    ).get_json()["data"]["entity_ref"]
    o_busy_rev_before = client.get(f"{API}/entities/operator/{o_busy_ref}").get_json()["data"]["revision"]
    o_busy_upd = client.post(
        f"{API}/entities/operator/{o_busy_ref}/update",
        json={
            "request_key": "n04-test-upd-o-busy-rev-01",
            "input": {"expected_revision": o_busy_rev_before, "fields": {"remark": "推进版本供旧版拒绝校验"}},
        },
    )
    assert o_busy_upd.status_code == 200 and o_busy_upd.get_json()["result"] == "committed"
    cal_month = client.get(
        f"{API}/entities/operator/{o_busy_ref}/calendar/month", query_string={"year": 2026, "month": 10}
    ).get_json()["data"]
    cal_day = next(d for d in cal_month["days"] if d["date"] == "2026-10-10")
    cal_up = client.post(
        f"{API}/entities/operator/{o_busy_ref}/calendar/upsert",
        json={
            "request_key": "n04-test-upsert-o-cal-01",
            "input": {
                "date": "2026-10-10",
                "expected_operator_revision": cal_month["operator_revision"],
                "expected_day": (
                    None
                    if cal_day["calendar_ref"] is None or cal_day["day_revision"] is None
                    else {"calendar_ref": cal_day["calendar_ref"], "revision": cal_day["day_revision"]}
                ),
                "expected_default_revision": cal_month["default_revision"],
                "fields": {
                    "type": "work",
                    "periods": [{"start": "08:00", "end": "16:00", "day_offset": 0}],
                    "eff": 100,
                    "allowNormal": "yes",
                    "allowUrgent": "yes",
                },
            },
        },
    )
    assert cal_up.status_code == 200, cal_up.get_json()

    o_list = {
        row["business_code"]: row for row in client.get(f"{API}/entities/operator").get_json()["data"]["entities"]
    }
    assert {"O1", "O-BUSY-CAL", "O-FREE-CAL"} <= set(o_list)
    for code, expected_deletable in (("O1", False), ("O-BUSY-CAL", False), ("O-FREE-CAL", True)):
        ref = o_list[code]["ref"]
        detail = client.get(f"{API}/entities/operator/{ref}").get_json()["data"]
        assert o_list[code]["capabilities"]["operator.delete"] is expected_deletable
        assert detail["capabilities"]["operator.delete"] is expected_deletable
        assert o_list[code]["relationships"]["counts"] == detail["relationships"]["counts"]
    assert o_list["O-BUSY-CAL"]["relationships"]["counts"]["OperatorCalendar.operator_id"] == 1
    assert o_list["O-FREE-CAL"]["relationships"]["counts"]["OperatorCalendar.operator_id"] == 0

    o_busy_stale = client.post(
        f"{API}/entities/operator/{o_busy_ref}/delete",
        json={"request_key": "n04-test-del-o-busy-stale-01", "input": {"expected_revision": o_busy_rev_before}},
    )
    assert o_busy_stale.status_code == 409 and o_busy_stale.get_json()["error"]["code"] == "stale_write"
    o_busy_rev = client.get(f"{API}/entities/operator/{o_busy_ref}").get_json()["data"]["revision"]
    o_busy_del = client.post(
        f"{API}/entities/operator/{o_busy_ref}/delete",
        json={"request_key": "n04-test-del-o-busy-cur-01", "input": {"expected_revision": o_busy_rev}},
    )
    assert o_busy_del.status_code == 409 and o_busy_del.get_json()["committed"] is False
    o_bulk = client.post(
        f"{API}/entities/operator/bulk-preview",
        json={"action": "delete", "refs": [o_busy_ref, o_free_ref], "scope": {}},
    ).get_json()["data"]
    o_bulk_by_code = {row["business_code"]: row for row in o_bulk["rows"]}
    assert o_bulk["can_confirm"] is False
    assert o_bulk_by_code["O-BUSY-CAL"]["result"] == "rejected" and o_bulk_by_code["O-BUSY-CAL"]["errors"]
    assert o_bulk_by_code["O-FREE-CAL"]["result"] == "delete" and not o_bulk_by_code["O-FREE-CAL"]["errors"]
    o_free_rev = client.get(f"{API}/entities/operator/{o_free_ref}").get_json()["data"]["revision"]
    o_free_del = client.post(
        f"{API}/entities/operator/{o_free_ref}/delete",
        json={"request_key": "n04-test-del-o-free-ok-01", "input": {"expected_revision": o_free_rev}},
    )
    assert o_free_del.status_code == 200 and o_free_del.get_json()["result"] == "committed"


def test_supplier_bounds_last_active_guard_and_resource_summary(env: Tuple[Any, Path]) -> None:
    client, db_path = env
    # 供应商默认周期边界 (0, 36500] 准入
    s2_ref = _ref(db_path, "supplier", "S2")
    for idx, bad_days in enumerate((0, -2, 36500.5, True, "3")):
        rev = client.get(f"{API}/entities/supplier/{s2_ref}").get_json()["data"]["revision"]
        resp = client.post(
            f"{API}/entities/supplier/{s2_ref}/update",
            json={
                "request_key": f"wb-suite-b-sup-bad-{idx:02d}",
                "input": {"expected_revision": rev, "fields": {"default_days": bad_days}},
            },
        )
        assert resp.status_code == 422 and resp.get_json()["error"]["code"] == "invalid_input"

    # 停用 S2 成功，但试图再停用最后一家可用供应商 S1 时必须被拦截
    before_sup = client.get(f"{API}/resources/summary").get_json()["data"]["metrics"]["groups"]["supplier"]["counts"]
    assert (before_sup["active"], before_sup["inactive"]) == (2, 0)
    s2_rev = client.get(f"{API}/entities/supplier/{s2_ref}").get_json()["data"]["revision"]
    dis_s2 = client.post(
        f"{API}/entities/supplier/{s2_ref}/update",
        json={
            "request_key": "wb-suite-b-sup-disable-s2",
            "input": {"expected_revision": s2_rev, "fields": {"status": "inactive"}},
        },
    )
    assert dis_s2.status_code == 200, dis_s2.get_json()
    s1_ref = _ref(db_path, "supplier", "S1")
    s1_rev = client.get(f"{API}/entities/supplier/{s1_ref}").get_json()["data"]["revision"]
    dis_s1 = client.post(
        f"{API}/entities/supplier/{s1_ref}/update",
        json={
            "request_key": "wb-suite-b-sup-disable-s1",
            "input": {"expected_revision": s1_rev, "fields": {"status": "inactive"}},
        },
    )
    assert dis_s1.status_code in (409, 422) and dis_s1.get_json()["ok"] is False

    # M07：停用班次与在岗人员双向准入（班次有在岗人员引用拒停用，请假后可停用，停用班次人员经表单或文件导入复岗均拦截）
    sh_created = client.post(
        f"{API}/entities/shift_profile/create",
        json={
            "request_key": "wb-m07-shift-create",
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
    o1_rev = client.get(f"{API}/entities/operator/{o1_ref}").get_json()["data"]["revision"]
    assert (
        client.post(
            f"{API}/entities/operator/{o1_ref}/update",
            json={
                "request_key": "wb-m07-op-bind-shift",
                "input": {"expected_revision": o1_rev, "relationships": {"shift_profile_ref": sh_ref}},
            },
        ).status_code
        == 200
    )
    # 1) 在岗人员引用该班次时，停用班次被 409 拦截
    sh_rev = client.get(f"{API}/entities/shift_profile/{sh_ref}").get_json()["data"]["revision"]
    dis_blocked = client.post(
        f"{API}/entities/shift_profile/{sh_ref}/update",
        json={
            "request_key": "wb-m07-shift-disable-blocked",
            "input": {"expected_revision": sh_rev, "fields": {"status": "inactive"}},
        },
    )
    assert dis_blocked.status_code == 409 and dis_blocked.get_json()["error"]["code"] == "constraint_conflict"
    # 2) 人员请假后允许停用该班次，但删除仍因历史绑定被拦截
    o1_rev = client.get(f"{API}/entities/operator/{o1_ref}").get_json()["data"]["revision"]
    assert (
        client.post(
            f"{API}/entities/operator/{o1_ref}/update",
            json={
                "request_key": "wb-m07-op-leave-01",
                "input": {"expected_revision": o1_rev, "fields": {"status": "leave"}},
            },
        ).status_code
        == 200
    )
    sh_rev = client.get(f"{API}/entities/shift_profile/{sh_ref}").get_json()["data"]["revision"]
    assert (
        client.post(
            f"{API}/entities/shift_profile/{sh_ref}/update",
            json={
                "request_key": "wb-m07-shift-disable-ok",
                "input": {"expected_revision": sh_rev, "fields": {"status": "inactive"}},
            },
        ).status_code
        == 200
    )
    sh_rev = client.get(f"{API}/entities/shift_profile/{sh_ref}").get_json()["data"]["revision"]
    assert (
        client.post(
            f"{API}/entities/shift_profile/{sh_ref}/delete",
            json={"request_key": "wb-m07-shift-del-blocked", "input": {"expected_revision": sh_rev}},
        ).status_code
        == 409
    )
    # 3) 表单复岗沿用已停用班次被 409 拦截；文件导入复岗沿用已停用班次在预检行被拒；清除班次后复岗成功
    o1_rev = client.get(f"{API}/entities/operator/{o1_ref}").get_json()["data"]["revision"]
    re_blocked = client.post(
        f"{API}/entities/operator/{o1_ref}/update",
        json={
            "request_key": "wb-m07-op-reactivate-blocked",
            "input": {"expected_revision": o1_rev, "fields": {"status": "active"}},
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
    o1_rev = client.get(f"{API}/entities/operator/{o1_ref}").get_json()["data"]["revision"]
    assert (
        client.post(
            f"{API}/entities/operator/{o1_ref}/update",
            json={
                "request_key": "wb-m07-op-reactivate-clear-shift",
                "input": {
                    "expected_revision": o1_rev,
                    "fields": {"status": "active"},
                    "relationships": {"shift_profile_ref": None},
                },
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
    f = client.post(f"{API}/entities/machine/facets", json={"scope": {"query": "M1"}, "column": "status"})
    assert f.status_code == 200 and f.get_json()["ok"] is True


def test_resource_and_relation_csv_import_export_roundtrip(env: Tuple[Any, Path]) -> None:
    client, db_path = env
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
    prev_json = prev.get_json()
    assert set(prev_json) == {"ok", "data", "meta"} and set(prev_json["meta"]) == {"as_of"}
    pdata = prev_json["data"]
    assert pdata["can_confirm"] is True and pdata["notices"] == []
    conf = client.post(
        f"{API}/imports/op_type/confirm",
        json={
            "request_key": "wb-suite-b-ot-import-0001",
            "input": {"preview_ref": pdata["preview_ref"]},
        },
    )
    assert conf.status_code == 200, conf.get_json()

    # 单步 POST 导出下载：全量、单选、空选、反序、工种类别冲突、异类 ref 404
    exp_dl = client.post(
        f"{API}/exports/op_type",
        json={"format": "csv", "selection": "all", "scope": {"category": "internal"}},
    )
    assert (
        exp_dl.status_code == 200
        and "OT-MILL" in exp_dl.data.decode("utf-8-sig")
        and exp_dl.headers.get("X-Workbench-As-Of")
        and exp_dl.headers.get("X-Workbench-Row-Count") == "2"
        and all("snapshot" not in k.lower() for k in exp_dl.headers.keys())
    )
    ot_in_ref = _ref(db_path, "op_type", "OT-IN")
    ot_mill_ref = _ref(db_path, "op_type", "OT-MILL")
    ot_ext_ref = _ref(db_path, "op_type", "OT-EXT")
    m1_ref = _ref(db_path, "machine", "M1")
    code_col = column_label("op_type", "business_code")

    ot_single = client.post(
        f"{API}/exports/op_type",
        json={"format": "csv", "selection": "selected", "scope": {"category": "internal"}, "refs": [ot_mill_ref]},
    )
    assert ot_single.status_code == 200 and ot_single.headers["X-Workbench-Row-Count"] == "1"
    assert [r[code_col].lstrip("'") for r in csv.DictReader(StringIO(ot_single.data.decode("utf-8-sig")))] == [
        "OT-MILL"
    ]

    ot_empty = client.post(
        f"{API}/exports/op_type",
        json={"format": "csv", "selection": "selected", "scope": {"category": "internal"}, "refs": []},
    )
    assert ot_empty.status_code == 200 and ot_empty.headers["X-Workbench-Row-Count"] == "0"
    assert list(csv.DictReader(StringIO(ot_empty.data.decode("utf-8-sig")))) == []

    ot_rev = client.post(
        f"{API}/exports/op_type",
        json={
            "format": "csv",
            "selection": "selected",
            "scope": {"category": "internal"},
            "refs": [ot_mill_ref, ot_in_ref],
        },
    )
    assert ot_rev.status_code == 200 and ot_rev.headers["X-Workbench-Row-Count"] == "2"
    assert [r[code_col].lstrip("'") for r in csv.DictReader(StringIO(ot_rev.data.decode("utf-8-sig")))] == [
        "OT-MILL",
        "OT-IN",
    ]

    ot_cat_mismatch = client.post(
        f"{API}/exports/op_type",
        json={"format": "csv", "selection": "selected", "scope": {"category": "internal"}, "refs": [ot_ext_ref]},
    )
    assert ot_cat_mismatch.status_code == 409 and ot_cat_mismatch.get_json()["error"]["code"] == "constraint_conflict"

    ot_wrong_kind = client.post(
        f"{API}/exports/op_type",
        json={"format": "csv", "selection": "selected", "scope": {"category": "internal"}, "refs": [m1_ref]},
    )
    assert ot_wrong_kind.status_code == 404 and ot_wrong_kind.get_json()["error"]["code"] == "entity_not_found"

    # 2) 关系文件（operator_machine）模板与单步 POST 导出闭环（含单选、空选、多人多授权、列筛选与异类 ref）
    tpl = client.get(f"{API}/relation-files/operator_machine/template", query_string={"format": "csv"})
    assert tpl.status_code == 200 and len(tpl.data) > 20
    with closing(open_test_connection(str(db_path))) as conn:
        conn.execute(
            "INSERT INTO Machines(machine_id, name, category, status, remark, created_at, updated_at) "
            "VALUES ('M2', '数控车2', 'precision', 'active', '', ?, ?)",
            (STAMP, STAMP),
        )
        conn.execute(
            "INSERT INTO Operators(operator_id, name, status, max_concurrent_machines, remark, created_at, updated_at) VALUES "
            "('O2', '李工', 'active', 1, '', ?, ?), ('O3', '赵工', 'inactive', 1, '', ?, ?)",
            (STAMP, STAMP, STAMP, STAMP),
        )
        conn.execute(
            "INSERT INTO OperatorMachine(id, operator_id, machine_id, skill_level, is_primary, created_at) VALUES "
            "(21, 'O1', 'M2', 'normal', 'no', ?), (22, 'O2', 'M1', 'beginner', 'no', ?)",
            (STAMP, STAMP),
        )
        conn.commit()
    o1_ref = _ref(db_path, "operator", "O1")
    o2_ref = _ref(db_path, "operator", "O2")
    o3_ref = _ref(db_path, "operator", "O3")

    rel_dl = client.post(
        f"{API}/relation-files/operator_machine/export",
        json={"format": "csv", "selection": "filtered", "scope": {"query": "O1"}},
    )
    assert (
        rel_dl.status_code == 200
        and rel_dl.headers.get("X-Workbench-As-Of")
        and rel_dl.headers.get("X-Workbench-Row-Count") == "2"
        and all("snapshot" not in k.lower() for k in rel_dl.headers.keys())
    )
    rel_o1_rows = list(csv.DictReader(StringIO(rel_dl.data.decode("utf-8-sig"))))
    assert [(r["工号"].lstrip("'"), r["设备编号"].lstrip("'")) for r in rel_o1_rows] == [("O1", "M1"), ("O1", "M2")]

    rel_empty = client.post(
        f"{API}/relation-files/operator_machine/export",
        json={"format": "csv", "selection": "selected", "scope": {}, "refs": []},
    )
    assert rel_empty.status_code == 200 and rel_empty.headers["X-Workbench-Row-Count"] == "0"
    assert list(csv.DictReader(StringIO(rel_empty.data.decode("utf-8-sig")))) == []

    rel_zero = client.post(
        f"{API}/relation-files/operator_machine/export",
        json={"format": "csv", "selection": "selected", "scope": {}, "refs": [o3_ref]},
    )
    assert rel_zero.status_code == 200 and rel_zero.headers["X-Workbench-Row-Count"] == "0"
    assert list(csv.DictReader(StringIO(rel_zero.data.decode("utf-8-sig")))) == []

    rel_multi = client.post(
        f"{API}/relation-files/operator_machine/export",
        json={"format": "csv", "selection": "selected", "scope": {}, "refs": [o2_ref, o1_ref]},
    )
    assert rel_multi.status_code == 200 and rel_multi.headers["X-Workbench-Row-Count"] == "3"
    rel_multi_rows = list(csv.DictReader(StringIO(rel_multi.data.decode("utf-8-sig"))))
    assert [
        (r["工号"].lstrip("'"), r["设备编号"].lstrip("'"), r["技能等级"].lstrip("'"), r["主操设备"].lstrip("'"))
        for r in rel_multi_rows
    ] == [
        ("O1", "M1", "熟练", "是"),
        ("O1", "M2", "普通", "否"),
        ("O2", "M1", "初级", "否"),
    ]

    status_options = client.post(f"{API}/entities/operator/facets", json={"scope": {}, "column": "status"}).get_json()[
        "data"
    ]["options"]
    active_key = next(opt["key"] for opt in status_options if opt["label"] == "在岗")
    rel_col_filter = client.post(
        f"{API}/relation-files/operator_machine/export",
        json={
            "format": "csv",
            "selection": "filtered",
            "scope": {"column_filters": {"status": {"mode": "include", "values": [active_key]}}},
        },
    )
    assert rel_col_filter.status_code == 200 and rel_col_filter.headers["X-Workbench-Row-Count"] == "3"
    rel_cf_rows = list(csv.DictReader(StringIO(rel_col_filter.data.decode("utf-8-sig"))))
    assert [(r["工号"].lstrip("'"), r["设备编号"].lstrip("'")) for r in rel_cf_rows] == [
        ("O1", "M1"),
        ("O1", "M2"),
        ("O2", "M1"),
    ]

    code_options = client.post(
        f"{API}/entities/operator/facets", json={"scope": {}, "column": "business_code"}
    ).get_json()["data"]["options"]
    o1_key = next(opt["key"] for opt in code_options if opt["label"] == "O1")
    rel_o1_col_filter = client.post(
        f"{API}/relation-files/operator_machine/export",
        json={
            "format": "csv",
            "selection": "filtered",
            "scope": {"column_filters": {"business_code": {"mode": "include", "values": [o1_key]}}},
        },
    )
    assert rel_o1_col_filter.status_code == 200 and rel_o1_col_filter.headers["X-Workbench-Row-Count"] == "2"
    rel_o1_cf_rows = list(csv.DictReader(StringIO(rel_o1_col_filter.data.decode("utf-8-sig"))))
    assert [(r["工号"].lstrip("'"), r["设备编号"].lstrip("'")) for r in rel_o1_cf_rows] == [
        ("O1", "M1"),
        ("O1", "M2"),
    ]

    rel_wrong_kind = client.post(
        f"{API}/relation-files/operator_machine/export",
        json={"format": "csv", "selection": "selected", "scope": {}, "refs": [m1_ref]},
    )
    assert rel_wrong_kind.status_code == 404 and rel_wrong_kind.get_json()["error"]["code"] == "entity_not_found"


def test_process_part_four_stage_confirm_snapshot_isolation_and_bulk_ops(env: Tuple[Any, Path]) -> None:
    client, db_path = env
    p1_ref = _ref(db_path, "part", "P1")

    def _pdetail(ref: str) -> Dict[str, Any]:
        r = client.get(f"{API}/entities/part/{ref}")
        assert r.status_code == 200, r.get_json()
        return r.get_json()

    def _stage_preview(action: str, payload: Dict[str, Any], source_stamp: str) -> Any:
        return client.post(
            f"{API}/process/{p1_ref}/stage-preview",
            json={"action": action, "input": payload, "source_stamp": source_stamp},
        )

    def _stage_confirm(action: str, payload: Dict[str, Any], key: str) -> Any:
        return client.post(
            f"{API}/process/{p1_ref}/{action}",
            json={"request_key": key, "input": payload},
        )

    # 1) 阶段一：路线确认（route-preview → route_confirm）
    d1 = _pdetail(p1_ref)
    route_payload = {"mode": "text", "route_raw": "1车削2热处理3热处理"}
    rprev = client.post(
        f"{API}/process/{p1_ref}/route-preview",
        json={**route_payload, "source_stamp": d1["meta"]["source_stamp"]},
    )
    assert rprev.status_code == 200, rprev.get_json()
    rconf = _stage_confirm(
        "route_confirm",
        {"preview_ref": rprev.get_json()["data"]["preview_ref"], "discard_group_refs": []},
        "wb-suite-b-route-confirm-1",
    )
    assert rconf.status_code == 200 and rconf.get_json()["result"] == "committed", rconf.get_json()

    # 2) 工艺无状态读与无关表（机台/人员更名）不推进 source_stamp，随后完成阶段二（source_confirm：选定 S1 并生成默认合并外协组）
    s1_ref = _ref(db_path, "supplier", "S1")
    d2 = _pdetail(p1_ref)
    assert set(d2["meta"]) == {"as_of", "source_stamp"}
    stamp2 = d2["meta"]["source_stamp"]
    with closing(open_test_connection(str(db_path))) as conn:
        conn.execute("UPDATE Machines SET name='更名机台' WHERE machine_id='M1'")
        conn.execute("UPDATE Operators SET name='更名人员' WHERE operator_id='O1'")
        conn.commit()
    reread = client.get(f"{API}/entities/part/{p1_ref}")
    assert reread.status_code == 200 and reread.get_json()["meta"]["source_stamp"] == stamp2

    src_ops = [
        {
            "ref": op["ref"],
            "source": op["source"],
            "op_type_ref": op["op_type_ref"],
            "supplier_ref": s1_ref if op["source"] == "external" else op["supplier_ref"],
        }
        for op in d2["data"]["operations"]
        if op["status"] == "active"
    ]
    src_payload = {"operations": src_ops, "discard_group_refs": []}
    sprev = _stage_preview("source_confirm", src_payload, stamp2)
    assert sprev.status_code == 200, sprev.get_json()
    sconf = _stage_confirm(
        "source_confirm",
        {"preview_ref": sprev.get_json()["data"]["preview_ref"], "discard_group_refs": []},
        "wb-suite-b-source-confirm-1",
    )
    assert sconf.status_code == 200 and sconf.get_json()["result"] == "committed", sconf.get_json()

    # 3) 阶段三：工时确认（hours_confirm）与阶段四：外协组确认（groups_confirm）
    d3 = _pdetail(p1_ref)["data"]
    hours_payload = {
        "expected_part_revision": d3["revision"],
        "operations": [
            {"ref": op["ref"], "setup_hours": 0.5, "unit_hours": 0.25}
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
    hconf = _stage_confirm("hours_confirm", hours_payload, "wb-suite-b-hours-confirm-1")
    assert hconf.status_code == 200 and hconf.get_json()["result"] == "committed", hconf.get_json()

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
        d4["meta"]["source_stamp"],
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
    gprev = _stage_preview("groups_confirm", grp_payload, d4["meta"]["source_stamp"])
    assert gprev.status_code == 200, gprev.get_json()
    gconf = _stage_confirm(
        "groups_confirm",
        {"preview_ref": gprev.get_json()["data"]["preview_ref"]},
        "wb-suite-b-groups-confirm-1",
    )
    assert gconf.status_code == 200 and gconf.get_json()["result"] == "committed", gconf.get_json()
    d_after_g = _pdetail(p1_ref)
    assert d_after_g["data"]["external_groups"][0]["total_days"] == 5.5

    # 通过正规拆组→填逐序外协周期→再合并，令成员工序携带真实逐序旧周期 ext_us，供 B06 实测纯换商保留与改绑清零
    split_payload = {"groups": [], "discard_group_refs": [d_after_g["data"]["external_groups"][0]["ref"]]}
    split_prev = _stage_preview("groups_confirm", split_payload, d_after_g["meta"]["source_stamp"])
    assert split_prev.status_code == 200, split_prev.get_json()
    assert (
        _stage_confirm(
            "groups_confirm",
            {"preview_ref": split_prev.get_json()["data"]["preview_ref"]},
            "wb-suite-b-groups-split-1",
        ).status_code
        == 200
    )
    d_split = _pdetail(p1_ref)["data"]
    assert (
        _stage_confirm(
            "hours_confirm",
            {
                "expected_part_revision": d_split["revision"],
                "operations": [
                    {"ref": op["ref"], "setup_hours": op["setup_hours"], "unit_hours": op["unit_hours"]}
                    if op["source"] == "internal"
                    else {"ref": op["ref"], "external_days": 3.0}
                    for op in d_split["operations"]
                    if op["status"] == "active"
                ],
                "groups": [],
            },
            "wb-suite-b-hours-ext-1",
        ).status_code
        == 200
    )
    d_remerge = _pdetail(p1_ref)
    remerge_ext_ops = [
        op for op in d_remerge["data"]["operations"] if op["status"] == "active" and op["source"] == "external"
    ]
    remerge_payload = {
        "groups": [
            {
                "ref": None,
                "operation_refs": [op["ref"] for op in remerge_ext_ops],
                "supplier_ref": s1_ref,
                "total_days": 5.5,
            }
        ],
        "discard_group_refs": [],
    }
    remerge_prev = _stage_preview("groups_confirm", remerge_payload, d_remerge["meta"]["source_stamp"])
    assert remerge_prev.status_code == 200, remerge_prev.get_json()
    assert (
        _stage_confirm(
            "groups_confirm",
            {"preview_ref": remerge_prev.get_json()["data"]["preview_ref"]},
            "wb-suite-b-groups-remerge-1",
        ).status_code
        == 200
    )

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
        "source_confirm", {"operations": swap_ops, "discard_group_refs": []}, d_swap["meta"]["source_stamp"]
    ).get_json()["data"]
    assert swap_prev["affected_groups"] == []
    assert (
        _stage_confirm(
            "source_confirm",
            {"preview_ref": swap_prev["preview_ref"], "discard_group_refs": []},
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
        assert (
            conn.execute(
                "SELECT ext_us FROM PartOperations WHERE part_no='P1' AND seq=2 AND status='active'"
            ).fetchone()[0]
            == 259200000000
        )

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
        "source_confirm", {"operations": rebind_ops, "discard_group_refs": []}, d_rebind["meta"]["source_stamp"]
    ).get_json()["data"]
    assert len(rebind_prev["affected_groups"]) == 1 and len(rebind_prev["created_groups"]) == 1
    discard_refs = [g["ref"] for g in rebind_prev["affected_groups"]]
    assert (
        _stage_confirm(
            "source_confirm",
            {"preview_ref": rebind_prev["preview_ref"], "discard_group_refs": discard_refs},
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
            for r in conn.execute(
                "SELECT seq, setup_us, unit_us, ext_us FROM PartOperations WHERE part_no='P1' AND status='active'"
            )
        }
        assert rows == {1: (None, None, None), 2: (None, None, None), 3: (None, None, None)}
    assert (
        _stage_confirm(
            "hours_confirm",
            {
                "expected_part_revision": d_hours["revision"],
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
        "source_confirm", {"operations": switch_ops, "discard_group_refs": []}, d_switch["meta"]["source_stamp"]
    ).get_json()["data"]
    assert (
        _stage_confirm(
            "source_confirm",
            {"preview_ref": switch_prev["preview_ref"], "discard_group_refs": []},
            "wb-b06-dual-switch-source",
        ).status_code
        == 200
    )
    with closing(open_test_connection(str(db_path))) as conn:
        assert tuple(
            conn.execute(
                "SELECT setup_us, unit_us, ext_us FROM PartOperations WHERE part_no='P1' AND seq=1 AND status='active'"
            ).fetchone()
        ) == (
            None,
            None,
            None,
        )

    # 4) 零件集合新建、Facets、批量删除预检与确认
    pcreate = client.post(
        f"{API}/process/parts/create",
        json={
            "request_key": "wb-suite-b-part-create-01",
            "input": {"business_code": "P-NEW", "label": "法兰盘", "route_raw": "车削", "remark": "created"},
        },
    )
    assert pcreate.status_code == 200, pcreate.get_json()
    pnew_ref = pcreate.get_json()["data"]["entity_ref"]

    facet = client.get(f"{API}/process-table/facets/business_code")
    assert facet.status_code == 200 and facet.get_json()["ok"] is True

    del_prev = client.post(
        f"{API}/process/parts/bulk-preview",
        json={
            "refs": [pnew_ref],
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
        conn.execute("INSERT INTO Machines(machine_id, name) VALUES ('M-OTHER', '数控车Φ121')")
        conn.execute("INSERT INTO MachineOpTypes(machine_id, op_type_id) VALUES ('M-OTHER', 'OT-IN')")
        conn.commit()
    ot_ref = _ref(db_path, "op_type", "OT-IN")
    res_q = client.post(f"{API}/entities/machine/query", json={"query": "φ120"})
    assert res_q.status_code == 200
    data = res_q.get_json()["data"]
    assert data["page"]["total"] == 1 and [row["business_code"] for row in data["entities"]] == ["M1"]
    rel_q = client.get(
        f"{API}/entities/op_type/{ot_ref}/relations", query_string={"relation": "machines", "query": "φ120"}
    )
    assert rel_q.status_code == 200
    data = rel_q.get_json()["data"]
    assert data["page"]["total"] == 1 and [row["business_code"] for row in data["entities"]] == ["M1"]


def test_operator_machine_permissions_remove_skips_active_and_qualification_check(env: Tuple[Any, Path]) -> None:
    """R4-②：人机双向授权单步 confirm 中 op=='remove' 跳过在岗/启用/工种资格校验，停用人员或停用设备仍可直接解除。"""
    client, db_path = env
    o1_ref = _ref(db_path, "operator", "O1")
    m1_ref = _ref(db_path, "machine", "M1")

    # 新增设备 M2 并与 O1 绑定，随后停用 O1（并移除 O1 技能）与停用 M1，分别从人员侧与设备侧解除授权
    with closing(open_test_connection(str(db_path))) as conn:
        conn.execute(
            "INSERT INTO Machines(machine_id, name, category, status, remark, created_at, updated_at) "
            "VALUES ('M2', '车床2', 'precision', 'active', '', ?, ?)",
            (STAMP, STAMP),
        )
        conn.execute("INSERT INTO MachineOpTypes(machine_id, op_type_id) VALUES ('M2', 'OT-IN')")
        conn.execute(
            "INSERT INTO OperatorMachine(id, operator_id, machine_id, skill_level, is_primary, created_at) "
            "VALUES (31, 'O1', 'M2', 'normal', 'no', ?)",
            (STAMP,),
        )
        conn.execute("UPDATE Operators SET status='inactive' WHERE operator_id='O1'")
        conn.execute("DELETE FROM OperatorSkill WHERE operator_id='O1'")
        conn.execute("UPDATE Machines SET status='inactive' WHERE machine_id='M1'")
        conn.commit()
    m2_ref = _ref(db_path, "machine", "M2")

    # 1) 人员侧：停用人员解除已有授权（op == 'remove'）直接 200 committed；
    #    随后对启用且已无现存关系的 M2（before_state=None）提交新增授权（op == 'add'），必按约束冲突返 409 constraint_conflict
    rem_op_side = client.post(
        f"{API}/entities/operator/{o1_ref}/machine-permissions/confirm",
        json={
            "request_key": "r4-perm-remove-op-side-ok",
            "input": {
                "changes": [
                    {
                        "machine_ref": m2_ref,
                        "op": "remove",
                        "before_state": {"skill_level": "normal", "is_primary": "no"},
                        "after_state": None,
                    }
                ]
            },
        },
    )
    assert rem_op_side.status_code == 200 and rem_op_side.get_json()["result"] == "committed", rem_op_side.get_json()

    add_denied = client.post(
        f"{API}/entities/operator/{o1_ref}/machine-permissions/confirm",
        json={
            "request_key": "r4-perm-add-inactive-denied",
            "input": {
                "changes": [
                    {
                        "machine_ref": m2_ref,
                        "op": "add",
                        "before_state": None,
                        "after_state": {"skill_level": "normal", "is_primary": "no"},
                    }
                ]
            },
        },
    )
    add_denied_body = add_denied.get_json()
    assert add_denied.status_code == 409 and add_denied_body["ok"] is False, add_denied_body
    assert add_denied_body["error"]["code"] == "constraint_conflict", add_denied_body

    # 2) 设备侧：停用设备对停用且无技能人员解除授权（op == 'remove'）直接 200 committed
    rem_m_side = client.post(
        f"{API}/entities/machine/{m1_ref}/operator-permissions/confirm",
        json={
            "request_key": "r4-perm-remove-mach-side-ok",
            "input": {
                "changes": [
                    {
                        "operator_ref": o1_ref,
                        "op": "remove",
                        "before_state": {"skill_level": "expert", "is_primary": "yes"},
                        "after_state": None,
                    }
                ]
            },
        },
    )
    assert rem_m_side.status_code == 200 and rem_m_side.get_json()["result"] == "committed", rem_m_side.get_json()

    with closing(open_test_connection(str(db_path))) as conn:
        assert conn.execute("SELECT COUNT(*) FROM OperatorMachine WHERE operator_id='O1'").fetchone()[0] == 0
