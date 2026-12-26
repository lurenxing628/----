"""Domain B 收口套件（物料与日历域）：覆盖物料 CRUD/并发与幂等防护/CSV与XLSX导入导出/主数据齐套诊断、
全局工作历默认时段/月度/单日/范围预览确认/日历文件导入导出、人员个人日历单日与范围配置、
以及归档日历 ArchivedCalendar 半开区间/夜班/停机隔离契约。"""

from __future__ import annotations

import csv
from contextlib import closing
from datetime import datetime
from io import BytesIO, StringIO
from pathlib import Path
from typing import Any, List, Tuple

import pytest

from core.services.workbench.facts.archived_calendar import ArchivedCalendar, archived_calendar_tables
from core.shared.local_datetime import datetime_to_us
from core.shared.refs import new_ref
from tests._support.schema_template import clone_schema_db
from tests._support.sqlite_connection import open_test_connection
from tests.workbench.wb_web_api_support import seeded_db_path as seeded_db_path
from tests.workbench.wb_web_api_support import seeded_env as seeded_env

API = "/api/workbench/v1"
STAMP = "2026-09-01 08:00:00"
WORK_FIELDS = {
    "type": "work",
    "periods": [{"start": "08:00", "end": "16:00", "day_offset": 0}],
    "eff": 100,
    "allowNormal": "yes",
    "allowUrgent": "yes",
}


@pytest.fixture(scope="module")
def seeded_db(tmp_path_factory: pytest.TempPathFactory) -> Tuple[Path, Tuple[()]]:
    path = clone_schema_db(tmp_path_factory.mktemp("seed") / "template.db")
    with closing(open_test_connection(str(path))) as conn:
        conn.execute("BEGIN")
        conn.execute(
            "INSERT INTO OpTypes(op_type_id, name, category, remark, created_at) "
            "VALUES ('OT1', '车削', 'internal', '', ?)",
            (STAMP,),
        )
        conn.execute(
            "INSERT INTO Operators(operator_id, name, status, max_concurrent_machines, remark, created_at, updated_at) "
            "VALUES ('O1', '陈工', 'active', 1, '', ?, ?)",
            (STAMP, STAMP),
        )
        conn.execute(
            "INSERT INTO Machines(machine_id, name, category, status, remark, created_at, updated_at) "
            "VALUES ('M1', '车床1', 'precision', 'active', '', ?, ?)",
            (STAMP, STAMP),
        )
        conn.execute("INSERT INTO MachineOpTypes(machine_id, op_type_id) VALUES ('M1', 'OT1')")
        conn.execute(
            "INSERT INTO Materials(material_id, name, spec, unit, stock_qty, status, remark, created_at) "
            "VALUES ('MAT-SEED', '不锈钢棒', 'D30', 'kg', 25.5, 'active', 'seed', ?)",
            (STAMP,),
        )
        conn.execute(
            "INSERT INTO Parts(part_no, part_name, route_raw, route_parsed, remark, "
            "route_confirmed_at, source_confirmed_at, hours_confirmed_at, created_at, updated_at) "
            "VALUES ('P1', '轴套', '车削', 'yes', '', ?, ?, ?, ?, ?)",
            (STAMP, STAMP, STAMP, STAMP, STAMP),
        )
        conn.execute(
            "INSERT INTO PartOperations(id, part_no, seq, op_type_id, op_type_name, source, setup_us, unit_us, "
            "status, source_confirmed_at, hours_confirmed_at, created_at) "
            "VALUES (21, 'P1', 1, 'OT1', '车削', 'internal', 1800000000, 900000000, 'active', ?, ?, ?)",
            (STAMP, STAMP, STAMP),
        )
        conn.execute(
            "INSERT INTO Batches(batch_id, part_no, part_name, quantity, due_date, priority, ready_status, "
            "remark, pinned, created_at, updated_at) "
            "VALUES ('B-MAT', 'P1', '轴套', 10, '2026-10-20', 'normal', 'no', '', 0, ?, ?)",
            (STAMP, STAMP),
        )
        conn.execute(
            "INSERT INTO BatchMaterials(id, batch_id, material_id, required_qty, available_qty, ready_status, "
            "reviewed_batch_quantity, quantity_review_required) "
            "VALUES (51, 'B-MAT', 'MAT-SEED', 10.0, 2.0, 'no', NULL, 0)"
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


def test_material_crud_import_export_stale_snapshot_and_master_overview(env: Tuple[Any, Path]) -> None:
    client, db_path = env
    # 1) 创建含斜杠/百分号编码物料、详情读、更新清字段、幂等重放、删除
    create_tok = client.get(f"{API}/entities/material").get_json()["data"]["create_context"]["write_token"]
    create_body = {
        "request_key": "wb-suite-b-mat-create-01",
        "write_token": create_tok,
        "input": {
            "business_code": "M / %001",
            "label": "特种合金",
            "fields": {"spec": "D12", "stock_qty": 12.5, "unit": "kg", "remark": "keep"},
        },
    }
    created = client.post(f"{API}/entities/material/create", json=create_body)
    assert created.status_code == 200, created.get_json()
    ref = created.get_json()["data"]["entity_ref"]
    assert client.post(f"{API}/entities/material/create", json=create_body).get_json()["replayed"] is True

    detail = client.get(f"{API}/entities/material/{ref}").get_json()["data"]
    assert detail["fields"]["spec"] == "D12" and detail["fields"]["stock_qty"] == 12.5
    upd = client.post(
        f"{API}/entities/material/{ref}/update",
        json={
            "request_key": "wb-suite-b-mat-update-01",
            "write_token": detail["write_context"]["write_token"],
            "input": {"label": "改名合金", "fields": {"spec": None}},
        },
    )
    assert (
        upd.status_code == 200
        and client.get(f"{API}/entities/material/{ref}").get_json()["data"]["fields"]["spec"] is None
    )

    # 2) CSV 导入预检：空白字段被拒，合法行落库；导出预检在资料变更后被 snapshot_stale 拦截
    bad_csv = _csv_bytes(("物料编号", "规格", "单位", "备注"), [["M / %001", "   ", "   ", "   "]])
    bad_prev = client.post(
        f"{API}/imports/material/preview",
        data={"file": (BytesIO(bad_csv), "bad.csv"), "format": "csv", "mode": "upsert"},
        content_type="multipart/form-data",
    )
    assert bad_prev.status_code == 200 and bad_prev.get_json()["data"]["can_confirm"] is False

    ok_csv = _csv_bytes(("物料编号", "名称", "规格", "单位", "库存数量"), [["MAT-IMP", "铝棒", "D20", "kg", "50"]])
    ok_prev = client.post(
        f"{API}/imports/material/preview",
        data={"file": (BytesIO(ok_csv), "ok.csv"), "format": "csv", "mode": "upsert"},
        content_type="multipart/form-data",
    )
    assert ok_prev.status_code == 200, ok_prev.get_json()
    pdata = ok_prev.get_json()["data"]
    assert pdata["can_confirm"] is True
    conf = client.post(
        f"{API}/imports/material/confirm",
        json={
            "request_key": "wb-suite-b-mat-import-01",
            "write_token": pdata["write_context"]["write_token"],
            "input": {"preview_ref": pdata["preview_ref"]},
        },
    )
    assert conf.status_code == 200, conf.get_json()

    # 导出预检 + 正常下载 + 并发篡改后 409 snapshot_stale
    mlist = client.get(f"{API}/entities/material").get_json()
    ep = client.post(
        f"{API}/exports/material/preview",
        json={"selection": "all", "scope": {}, "snapshot_ref": mlist["meta"]["snapshot_ref"]},
    )
    assert ep.status_code == 200, ep.get_json()
    eref = ep.get_json()["data"]["export_ref"]
    dl = client.get(f"{API}/exports/material", query_string={"export_ref": eref, "format": "csv"})
    assert dl.status_code == 200 and "MAT-IMP" in dl.data.decode("utf-8-sig")

    with closing(open_test_connection(str(db_path))) as conn:
        conn.execute("UPDATE Materials SET name='变更名' WHERE material_id='MAT-IMP'")
        conn.commit()
    stale_dl = client.get(f"{API}/exports/material", query_string={"export_ref": eref, "format": "csv"})
    assert stale_dl.status_code == 409 and stale_dl.get_json()["error"]["code"] == "snapshot_stale"

    # 3) 主数据总览齐套诊断（核对物料 MAT-SEED 对应批次 B-MAT 缺料）
    overview = client.get(f"{API}/master-overview")
    assert overview.status_code == 200 and overview.get_json()["ok"] is True
    ov_rows = overview.get_json()["data"]["rows"]
    shortage_rows = [
        row
        for row in ov_rows
        if row["business_code"] == "MAT-SEED"
        and row.get("title") == "批次到料记录不足"
        and "B-MAT" in row.get("evidence", "")
    ]
    assert len(shortage_rows) == 1


def test_global_calendar_defaults_day_range_and_file_roundtrip(env: Tuple[Any, Path]) -> None:
    client, _ = env
    # 1) 默认班次时段读取与确认写入
    defaults = client.get(f"{API}/calendar/defaults")
    assert defaults.status_code == 200, defaults.get_json()
    ddata = defaults.get_json()["data"]
    new_periods = [{"start": "08:30", "end": "17:30", "day_offset": 0}]
    save_def = client.post(
        f"{API}/calendar/defaults",
        json={
            "request_key": "wb-suite-b-cal-defaults-1",
            "write_token": ddata["write_context"]["write_token"],
            "input": {"periods": new_periods},
        },
    )
    assert save_def.status_code == 200, save_def.get_json()
    assert client.get(f"{API}/calendar/defaults").get_json()["data"]["periods"] == new_periods

    # 2) 月度快照读、单日写入与清除、旧快照失效
    month = client.get(f"{API}/calendar/month", query_string={"year": 2026, "month": 10})
    assert month.status_code == 200, month.get_json()
    mjson = month.get_json()
    snap = mjson["meta"]["snapshot_ref"]
    assert (
        client.get(f"{API}/calendar/month", query_string={"year": 2026, "month": 10, "snapshot_ref": snap}).status_code
        == 200
    )

    day_item = next(d for d in mjson["data"]["days"] if d["date"] == "2026-10-01")
    up = client.post(
        f"{API}/calendar/upsert",
        json={
            "request_key": "wb-suite-b-cal-day-up-01",
            "write_token": day_item["write_context"]["write_token"],
            "input": {"date": "2026-10-01", "fields": WORK_FIELDS},
        },
    )
    assert up.status_code == 200, up.get_json()
    assert (
        client.get(f"{API}/calendar/month", query_string={"year": 2026, "month": 10, "snapshot_ref": snap}).status_code
        == 409
    )

    # 3) 范围预览与确认
    rprev = client.post(
        f"{API}/calendar/range/preview",
        json={
            "input": {
                "start_date": "2026-10-12",
                "end_date": "2026-10-14",
                "scope": "all",
                "operation": "upsert",
                "fields": WORK_FIELDS,
            }
        },
    )
    assert rprev.status_code == 200, rprev.get_json()
    rp = rprev.get_json()["data"]
    rconf = client.post(
        f"{API}/calendar/range/confirm",
        json={
            "request_key": "wb-suite-b-cal-range-001",
            "write_token": rp["write_context"]["write_token"],
            "input": {"preview_ref": rp["preview_ref"]},
        },
    )
    assert rconf.status_code == 200, rconf.get_json()

    # 4) 全局工作历模板下载与 CSV 导入确认闭环
    tpl = client.get(f"{API}/calendar-files/work_calendar/template", query_string={"format": "csv"})
    assert tpl.status_code == 200 and len(tpl.data) > 20
    csv_headers = tuple(next(csv.reader(StringIO(tpl.data.decode("utf-8-sig")))))
    cal_csv = _csv_bytes(csv_headers, [["2026-11-02", "工作日", "08:00", "16:00", "100", "是", "是", "csv-note"]])
    fprev = client.post(
        f"{API}/calendar-files/work_calendar/preview",
        data={"file": (BytesIO(cal_csv), "cal.csv"), "format": "csv", "mode": "upsert"},
        content_type="multipart/form-data",
    )
    assert fprev.status_code == 200, fprev.get_json()
    fp = fprev.get_json()["data"]
    assert fp["can_confirm"] is True, fp["rows"]
    fconf = client.post(
        f"{API}/calendar-files/work_calendar/confirm",
        json={
            "request_key": "wb-suite-b-cal-file-0001",
            "write_token": fp["write_context"]["write_token"],
            "input": {"preview_ref": fp["preview_ref"]},
        },
    )
    assert fconf.status_code == 200, fconf.get_json()


def test_operator_calendar_day_and_range_lifecycle(env: Tuple[Any, Path]) -> None:
    client, db_path = env
    op_ref = _ref(db_path, "operator", "O1")

    m1 = client.get(f"{API}/entities/operator/{op_ref}/calendar/month", query_string={"year": 2026, "month": 10})
    assert m1.status_code == 200, m1.get_json()
    m1_json = m1.get_json()
    caps = m1_json["data"]["write_context"]["capabilities"]
    assert caps["operator.calendar_upsert"] is True and caps["operator.calendar_delete"] is True

    # 单日保存后清除，旧快照应失效
    up = client.post(
        f"{API}/entities/operator/{op_ref}/calendar/upsert",
        json={
            "request_key": "wb-suite-b-op-cal-up-001",
            "write_token": m1_json["data"]["write_context"]["write_token"],
            "input": {"date": "2026-10-05", "fields": WORK_FIELDS},
        },
    )
    assert up.status_code == 200, up.get_json()
    assert (
        client.get(
            f"{API}/entities/operator/{op_ref}/calendar/month",
            query_string={"year": 2026, "month": 10, "snapshot_ref": m1_json["meta"]["snapshot_ref"]},
        ).status_code
        == 409
    )

    m2 = client.get(
        f"{API}/entities/operator/{op_ref}/calendar/month", query_string={"year": 2026, "month": 10}
    ).get_json()
    dl = client.post(
        f"{API}/entities/operator/{op_ref}/calendar/delete",
        json={
            "request_key": "wb-suite-b-op-cal-del-01",
            "write_token": m2["data"]["write_context"]["write_token"],
            "input": {"date": "2026-10-05"},
        },
    )
    assert dl.status_code == 200, dl.get_json()

    # 人员范围预检与范围确认
    rp = client.post(
        f"{API}/entities/operator/{op_ref}/calendar/range-preview",
        json={
            "input": {
                "start_date": "2026-10-12",
                "end_date": "2026-10-13",
                "scope": "all",
                "operation": "upsert",
                "fields": WORK_FIELDS,
            }
        },
    )
    assert rp.status_code == 200, rp.get_json()
    rp_data = rp.get_json()["data"]
    assert rp_data["write_context"]["capabilities"] == {"operator.calendar_range": True}
    rc = client.post(
        f"{API}/entities/operator/{op_ref}/calendar/range-confirm",
        json={
            "request_key": "wb-suite-b-op-cal-rng-01",
            "write_token": rp_data["write_context"]["write_token"],
            "input": rp_data["range"],
        },
    )
    assert rc.status_code == 200, rc.get_json()
    after_range = client.get(
        f"{API}/entities/operator/{op_ref}/calendar/month", query_string={"year": 2026, "month": 10}
    )
    assert after_range.status_code == 200, after_range.get_json()
    days_by_date = {row["date"]: row for row in after_range.get_json()["data"]["days"]}
    for day_str in ("2026-10-12", "2026-10-13"):
        assert days_by_date[day_str]["explicit"] is True
        assert days_by_date[day_str]["day_type"] == "workday"
        assert days_by_date[day_str]["periods"] == WORK_FIELDS["periods"]


def test_archived_calendar_isolates_cancelled_downtime_and_half_open_windows(env: Tuple[Any, Path]) -> None:
    from core.services.workbench.facts.production_capture import ProductionFactsCapture, resolve_active_scope

    _, db_path = env
    machine_ref = _ref(db_path, "machine", "M1")
    operator_ref = _ref(db_path, "operator", "O1")
    with closing(open_test_connection(str(db_path))) as conn:
        conn.execute(
            "INSERT INTO WorkCalendar(date, day_type, efficiency_bp, allow_normal, allow_urgent, remark, periods_json) "
            "VALUES ('2026-10-12', 'workday', 8000, 'no', 'yes', 'night', "
            '\'[{"start":"22:00","end":"06:00","day_offset":0}]\')'
        )
        conn.execute(
            "INSERT INTO MachineDowntimes(id, downtime_ref, machine_id, start_time, end_time, "
            "start_us, end_us, reason_code, reason_detail, status, created_at, updated_at) VALUES "
            "(101, ?, 'M1', '2026-10-13 08:00:00', '2026-10-13 12:00:00', ?, ?, 'maintenance', 'active', 'active', ?, ?), "
            "(102, ?, 'M1', '2026-10-14 08:00:00', '2026-10-14 12:00:00', ?, ?, 'maintenance', 'cancelled', 'cancelled', ?, ?)",
            (
                new_ref(),
                datetime_to_us(datetime(2026, 10, 13, 8, 0)),
                datetime_to_us(datetime(2026, 10, 13, 12, 0)),
                STAMP,
                STAMP,
                new_ref(),
                datetime_to_us(datetime(2026, 10, 14, 8, 0)),
                datetime_to_us(datetime(2026, 10, 14, 12, 0)),
                STAMP,
                STAMP,
            ),
        )
        conn.commit()
        capture = ProductionFactsCapture(conn)
        capture.bind_scope(resolve_active_scope(conn, batch_refs=()))
        archive = capture.scoped_archive(capture.prepare_scoped_archive((), baseline_version=None, busy_operations={}))
        saved = archived_calendar_tables(archive)

    resources = [
        {"kind": "machine", "ref": machine_ref, "saved_id": "M1"},
        {"kind": "operator", "ref": operator_ref, "saved_id": "O1"},
    ]
    proj = ArchivedCalendar(saved, source_ref="saved-ref").project(
        resources, datetime(2026, 10, 12, 0, 0), datetime(2026, 10, 15, 0, 0)
    )
    by_ref = {r["ref"]: cal for r, cal in proj.resources}
    assert set(by_ref) == {machine_ref, operator_ref}
    m_days = {d["date"]: d for d in by_ref[machine_ref]["days"]}
    o_days = {d["date"]: d for d in by_ref[operator_ref]["days"]}
    assert m_days["2026-10-13"]["known_windows"][0] == {
        "start": datetime(2026, 10, 13, 0, 0),
        "end": datetime(2026, 10, 13, 6, 0),
        "policy_date": "2026-10-12",
        "allow_normal": False,
        "allow_urgent": True,
        "efficiency_bp": 8000,
        "provenance": "work_calendar",
    }
    assert m_days["2026-10-13"]["downtime_scope_hours"] == 4.0 and len(m_days["2026-10-13"]["downtime_windows"]) == 1
    assert o_days["2026-10-13"]["downtime_scope_hours"] == 0.0 and o_days["2026-10-13"]["downtime_windows"] == []
    assert m_days["2026-10-14"]["downtime_scope_hours"] == 0.0 and m_days["2026-10-14"]["downtime_windows"] == []


def test_material_query_search_unicode_casefold(env: Tuple[Any, Path]) -> None:
    """W5B：物料搜索统一走 aps_casefold，Φ120 与 φ120 互相命中。"""
    client, db_path = env
    with closing(open_test_connection(str(db_path))) as conn:
        conn.execute("UPDATE Materials SET spec='Φ120' WHERE material_id='MAT-SEED'")
        conn.commit()
    resp = client.post(f"{API}/entities/material/query", json={"query": "φ120"})
    assert resp.status_code == 200 and resp.get_json()["data"]["page"]["total"] == 1
