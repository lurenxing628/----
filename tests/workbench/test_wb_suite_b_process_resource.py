"""Domain B 收口套件（工艺与资源主数据域）：覆盖工种/设备/人员/供应商/设备组/班次 CRUD 与幂等/并发防护、
供应商周期与最后可用保护、资源汇总/表格查询/Facets/关系分页与权限维护、资源及关系文件导入导出、
以及零件工艺新建/四阶段确认链（路线/来源/工时/外协组）/快照隔离与批量操作。"""

from __future__ import annotations

import csv
import importlib
import logging
import os
import shutil
from contextlib import closing
from io import BytesIO, StringIO
from pathlib import Path
from typing import Any, Dict, List, Tuple

import pytest

from core.infrastructure.database import ensure_schema
from core.models.workbench_resource_file import column_label
from tests._support.paths import REPO_ROOT
from tests._support.sqlite_connection import open_test_connection

API = "/api/workbench/v1"
SCHEMA_PATH = REPO_ROOT / "schema.sql"
STAMP = "2026-09-01 08:00:00"


def _seed_template_db(path: Path) -> None:
    ensure_schema(str(path), logging.getLogger(__name__), schema_path=str(SCHEMA_PATH))
    with closing(open_test_connection(str(path))) as conn:
        conn.execute("BEGIN")
        conn.execute(
            "INSERT INTO OpTypes(op_type_id, name, category, remark, created_at) VALUES "
            "('OT-IN', '车削', 'internal', '', ?), ('OT-EXT', '热处理', 'external', '', ?)",
            (STAMP, STAMP),
        )
        conn.execute(
            "INSERT INTO Operators(operator_id, name, status, max_concurrent_machines, remark, team_id, created_at, updated_at) "
            "VALUES ('O1', '王工', 'active', 1, '', 'T1', ?, ?)",
            (STAMP, STAMP),
        )
        conn.execute(
            "INSERT INTO Machines(machine_id, name, category, status, remark, team_id, created_at, updated_at) "
            "VALUES ('M1', '数控车1', 'precision', 'active', '', 'T1', ?, ?)",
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
            "VALUES ('P1', '主轴', '车削-热处理', 'yes', '', NULL, NULL, NULL, ?, ?)",
            (STAMP, STAMP),
        )
        conn.execute(
            "INSERT INTO ExternalGroups(group_id, part_no, start_seq, end_seq, merge_mode, total_us, supplier_id, remark, created_at) "
            "VALUES ('EG1', 'P1', 2, 2, 'merged', 259200000000, 'S1', '', ?)",
            (STAMP,),
        )
        conn.execute(
            "INSERT INTO PartOperations(id, part_no, seq, op_type_id, op_type_name, source, supplier_id, "
            "ext_us, ext_group_id, setup_us, unit_us, status, source_confirmed_at, hours_confirmed_at, created_at) VALUES "
            "(21, 'P1', 1, 'OT-IN', '车削', 'internal', NULL, NULL, NULL, 1800000000, 900000000, 'active', NULL, NULL, ?), "
            "(22, 'P1', 2, 'OT-EXT', '热处理', 'external', 'S1', 259200000000, 'EG1', NULL, NULL, 'active', NULL, NULL, ?)",
            (STAMP, STAMP),
        )
        assert not conn.execute("PRAGMA foreign_key_check").fetchall()
        conn.commit()


@pytest.fixture(scope="module")
def _pr_module_env(tmp_path_factory: pytest.TempPathFactory) -> Tuple[Any, Path, Path]:
    root = tmp_path_factory.mktemp("wb_suite_b_process_resource")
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
def env(_pr_module_env: Tuple[Any, Path, Path]) -> Tuple[Any, Path]:
    client, tpl_db, live_db = _pr_module_env
    for suffix in ("-wal", "-shm"):
        side = Path(str(live_db) + suffix)
        if side.exists():
            side.unlink()
    shutil.copyfile(str(tpl_db), str(live_db))
    return client, live_db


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
            "pattern": [{"day_offset": 0, "is_rest": False, "periods": [{"start": "08:00", "end": "16:00", "day_offset": 0}]}],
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
        json={"request_key": f"wb-suite-b-res-upd-{kind}", "write_token": before["write_context"]["write_token"], "input": {"label": "Updated"}},
    )
    assert upd.status_code == 200 and upd.get_json()["result"] == "committed"
    stale = client.post(
        f"{API}/entities/{kind}/{ref}/update",
        json={"request_key": f"wb-suite-b-res-stale-{kind}", "write_token": before["write_context"]["write_token"], "input": {"label": "Stale"}},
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
            json={"request_key": f"wb-suite-b-sup-bad-{idx:02d}", "write_token": token, "input": {"fields": {"default_days": bad_days}}},
        )
        assert resp.status_code == 422 and resp.get_json()["error"]["code"] == "invalid_input"

    # 停用 S2 成功，但试图再停用最后一家可用供应商 S1 时必须被拦截
    s2_tok = client.get(f"{API}/entities/supplier/{s2_ref}").get_json()["data"]["write_context"]["write_token"]
    dis_s2 = client.post(
        f"{API}/entities/supplier/{s2_ref}/update",
        json={"request_key": "wb-suite-b-sup-disable-s2", "write_token": s2_tok, "input": {"fields": {"status": "inactive"}}},
    )
    assert dis_s2.status_code == 200, dis_s2.get_json()
    s1_ref = _ref(db_path, "supplier", "S1")
    s1_tok = client.get(f"{API}/entities/supplier/{s1_ref}").get_json()["data"]["write_context"]["write_token"]
    dis_s1 = client.post(
        f"{API}/entities/supplier/{s1_ref}/update",
        json={"request_key": "wb-suite-b-sup-disable-s1", "write_token": s1_tok, "input": {"fields": {"status": "inactive"}}},
    )
    assert dis_s1.status_code in (409, 422) and dis_s1.get_json()["ok"] is False

    # 资源汇总与关系分页查询
    summary = client.get(f"{API}/resources/summary")
    assert summary.status_code == 200 and summary.get_json()["ok"] is True
    ot_ref = _ref(db_path, "op_type", "OT-IN")
    rel = client.get(f"{API}/entities/op_type/{ot_ref}/relations", query_string={"relation": "operators"})
    assert rel.status_code == 200 and len(rel.get_json()["data"]["entities"]) == 1

    # 资源表格 query / facets
    q = client.post(f"{API}/entities/machine/query", json={"query": "M1"})
    assert q.status_code == 200 and q.get_json()["data"]["page"]["total"] == 1
    snap = q.get_json()["meta"]["snapshot_ref"]
    f = client.post(f"{API}/entities/machine/facets", json={"scope": {"query": "M1", "snapshot_ref": snap}, "column": "status"})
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

    # 1) 阶段一：路线确认（route-preview → route_confirm）
    d1 = _pdetail(p1_ref)
    route_payload = {"mode": "text", "route_raw": "车削-热处理"}
    rprev = client.post(
        f"{API}/process/{p1_ref}/route-preview",
        json={**route_payload, "snapshot_ref": d1["meta"]["snapshot_ref"]},
    )
    assert rprev.status_code == 200, rprev.get_json()
    rtok = rprev.get_json()["data"]["write_context"]["write_token"]
    rconf = client.post(
        f"{API}/process/{p1_ref}/route_confirm",
        json={
            "request_key": "wb-suite-b-route-confirm-1",
            "write_token": rtok,
            "input": {"route": route_payload, "discard_group_refs": []},
        },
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
    sprev = client.post(
        f"{API}/process/{p1_ref}/stage-preview",
        json={"action": "source_confirm", "input": src_payload, "snapshot_ref": snap2},
    )
    assert sprev.status_code == 200, sprev.get_json()
    sconf = client.post(
        f"{API}/process/{p1_ref}/source_confirm",
        json={
            "request_key": "wb-suite-b-source-confirm-1",
            "write_token": sprev.get_json()["data"]["write_context"]["write_token"],
            "input": src_payload,
        },
    )
    assert sconf.status_code == 200, sconf.get_json()

    # 3) 阶段三：工时确认（hours_confirm）与阶段四：外协组确认（groups_confirm）
    d3 = _pdetail(p1_ref)["data"]
    active_ops = [op for op in d3["operations"] if op["status"] == "active"]
    hours_payload = {
        "operations": [
            {"ref": op["ref"], "setup_hours": op["setup_hours"], "unit_hours": op["unit_hours"]}
            if op["source"] == "internal"
            else {"ref": op["ref"], "external_days": op["external_days"]}
            for op in active_ops
        ],
        "groups": [{"ref": g["ref"], "total_days": g["total_days"]} for g in d3["external_groups"] if g["merge_mode"] == "merged"],
    }
    hconf = client.post(
        f"{API}/process/{p1_ref}/hours_confirm",
        json={"request_key": "wb-suite-b-hours-confirm-1", "write_token": d3["write_context"]["write_token"], "input": hours_payload},
    )
    assert hconf.status_code == 200, hconf.get_json()

    d4 = _pdetail(p1_ref)
    ext_ops = [op for op in d4["data"]["operations"] if op["status"] == "active" and op["source"] == "external"]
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
    gprev = client.post(
        f"{API}/process/{p1_ref}/stage-preview",
        json={"action": "groups_confirm", "input": grp_payload, "snapshot_ref": d4["meta"]["snapshot_ref"]},
    )
    assert gprev.status_code == 200, gprev.get_json()
    gconf = client.post(
        f"{API}/process/{p1_ref}/groups_confirm",
        json={
            "request_key": "wb-suite-b-groups-confirm-1",
            "write_token": gprev.get_json()["data"]["write_context"]["write_token"],
            "input": grp_payload,
        },
    )
    assert gconf.status_code == 200, gconf.get_json()
    assert _pdetail(p1_ref)["data"]["external_groups"][0]["total_days"] == 5.5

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
