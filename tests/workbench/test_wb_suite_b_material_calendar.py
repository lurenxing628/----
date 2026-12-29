"""Domain B 收口套件（物料与日历域）：覆盖物料 CRUD/并发与幂等防护/CSV与XLSX导入导出/主数据齐套诊断、
全局工作历默认时段/月度/单日/范围预览确认/日历文件导入导出、人员个人日历单日与范围配置、
以及归档日历 ArchivedCalendar 半开区间/夜班/停机隔离契约。"""

from __future__ import annotations

import csv
import json
from contextlib import closing
from datetime import datetime
from io import BytesIO, StringIO
from pathlib import Path
from typing import Any, Dict, List, Tuple

import pytest

from core.services.workbench.facts.archived_calendar import ArchivedCalendar, archived_calendar_tables
from core.shared.local_datetime import datetime_to_us
from core.shared.refs import new_ref
from tests._support.schema_template import clone_schema_db
from tests._support.sqlite_connection import open_test_connection
from tests.workbench.wb_web_api_support import seeded_db_path as seeded_db_path
from tests.workbench.wb_web_api_support import seeded_env as seeded_env
from web.runtime_host import install_wall_clock, wall_clock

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
            "INSERT INTO BatchMaterials(id, batch_id, material_id, required_micro, available_micro, ready_status, "
            "reviewed_batch_quantity, quantity_review_required) "
            "VALUES (51, 'B-MAT', 'MAT-SEED', 10000000, 2000000, 'no', NULL, 0)"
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


def _expected_day(day_item: Dict[str, Any]) -> Any:
    if day_item["calendar_ref"] is None or day_item["day_revision"] is None:
        return None
    return {"calendar_ref": day_item["calendar_ref"], "revision": day_item["day_revision"]}


def test_material_crud_import_export_stale_snapshot_and_master_overview(env: Tuple[Any, Path]) -> None:
    client, db_path = env
    # 1) 创建含斜杠/百分号编码物料、详情读、更新清字段
    create_body = {
        "request_key": "wb-suite-b-mat-create-01",
        "input": {
            "business_code": "M / %001",
            "label": "特种合金",
            "fields": {"spec": "D12", "stock_qty": 12.5, "unit": "kg", "remark": "keep"},
        },
    }
    created = client.post(f"{API}/entities/material/create", json=create_body)
    assert created.status_code == 200, created.get_json()
    ref = created.get_json()["data"]["entity_ref"]

    detail = client.get(f"{API}/entities/material/{ref}").get_json()["data"]
    assert detail["fields"]["spec"] == "D12" and detail["fields"]["stock_qty"] == 12.5
    upd = client.post(
        f"{API}/entities/material/{ref}/update",
        json={
            "request_key": "wb-suite-b-mat-update-01",
            "input": {"expected_revision": detail["revision"], "label": "改名合金", "fields": {"spec": None}},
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
    ok_prev_json = ok_prev.get_json()
    assert set(ok_prev_json) == {"ok", "data", "meta"} and set(ok_prev_json["meta"]) == {"as_of"}
    pdata = ok_prev_json["data"]
    assert pdata["can_confirm"] is True and pdata["notices"] == []
    conf = client.post(
        f"{API}/imports/material/confirm",
        json={
            "request_key": "wb-suite-b-mat-import-01",
            "input": {"preview_ref": pdata["preview_ref"]},
        },
    )
    assert conf.status_code == 200, conf.get_json()

    # 单步 POST 导出（全量与选中）+ 资料变更后立即导出可见新值
    dl = client.post(f"{API}/exports/material", json={"format": "csv", "selection": "all", "scope": {}})
    assert (
        dl.status_code == 200
        and "MAT-IMP" in dl.data.decode("utf-8-sig")
        and dl.headers.get("X-Workbench-As-Of")
        and dl.headers.get("X-Workbench-Row-Count") is not None
        and all("snapshot" not in k.lower() for k in dl.headers.keys())
    )
    mat_imp_ref = _ref(db_path, "material", "MAT-IMP")
    mat_seed_ref = _ref(db_path, "material", "MAT-SEED")
    sel_dl = client.post(
        f"{API}/exports/material",
        json={"format": "csv", "selection": "selected", "scope": {}, "refs": [mat_imp_ref]},
    )
    assert sel_dl.status_code == 200 and sel_dl.headers["X-Workbench-Row-Count"] == "1"
    sel_rows = list(csv.DictReader(StringIO(sel_dl.data.decode("utf-8-sig"))))
    assert [row["物料编号"].lstrip("'") for row in sel_rows] == ["MAT-IMP"]

    empty_dl = client.post(
        f"{API}/exports/material",
        json={"format": "csv", "selection": "selected", "scope": {}, "refs": []},
    )
    assert empty_dl.status_code == 200 and empty_dl.headers["X-Workbench-Row-Count"] == "0"
    assert list(csv.DictReader(StringIO(empty_dl.data.decode("utf-8-sig")))) == []

    for ordered_refs, expected_codes in (
        ([mat_imp_ref, mat_seed_ref], ["MAT-IMP", "MAT-SEED"]),
        ([mat_seed_ref, mat_imp_ref], ["MAT-SEED", "MAT-IMP"]),
    ):
        ord_dl = client.post(
            f"{API}/exports/material",
            json={"format": "csv", "selection": "selected", "scope": {}, "refs": ordered_refs},
        )
        assert ord_dl.status_code == 200 and ord_dl.headers["X-Workbench-Row-Count"] == "2"
        ord_rows = list(csv.DictReader(StringIO(ord_dl.data.decode("utf-8-sig"))))
        assert [row["物料编号"].lstrip("'") for row in ord_rows] == expected_codes

    wrong_kind = client.post(
        f"{API}/exports/material",
        json={"format": "csv", "selection": "selected", "scope": {}, "refs": [_ref(db_path, "machine", "M1")]},
    )
    assert wrong_kind.status_code == 404 and wrong_kind.get_json()["error"]["code"] == "entity_not_found"

    with closing(open_test_connection(str(db_path))) as conn:
        conn.execute("UPDATE Materials SET name='变更名' WHERE material_id='MAT-IMP'")
        conn.commit()
    fresh_dl = client.post(
        f"{API}/exports/material",
        json={"format": "csv", "selection": "selected", "scope": {}, "refs": [mat_imp_ref]},
    )
    assert fresh_dl.status_code == 200 and "变更名" in fresh_dl.data.decode("utf-8-sig")

    # 3) A8：主数据总览齐套诊断（核对物料 MAT-SEED 对应批次 B-MAT 缺料）与 as_of + source_stamp 导出防漂移
    overview = client.get(f"{API}/master-overview")
    ov_json = overview.get_json()
    assert overview.status_code == 200 and ov_json["ok"] is True
    assert set(ov_json["meta"]) == {"as_of", "source_stamp"}
    ov_rows = ov_json["data"]["rows"]
    shortage_rows = [
        row
        for row in ov_rows
        if row["business_code"] == "MAT-SEED"
        and row.get("title") == "批次到料记录不足"
        and "B-MAT" in row.get("evidence", "")
    ]
    assert len(shortage_rows) == 1
    ov_exp = client.get(
        f"{API}/master-overview/export",
        query_string={"as_of": ov_json["meta"]["as_of"], "source_stamp": ov_json["meta"]["source_stamp"]},
    )
    assert (
        ov_exp.status_code == 200
        and ov_exp.headers["X-Workbench-As-Of"] == ov_json["meta"]["as_of"]
        and ov_exp.headers.get("X-Workbench-Row-Count") is not None
        and all("snapshot" not in k.lower() for k in ov_exp.headers.keys())
    )
    with closing(open_test_connection(str(db_path))) as conn:
        conn.execute("UPDATE Materials SET remark='ov-changed' WHERE material_id='MAT-IMP'")
        conn.commit()
    ov_stale = client.get(
        f"{API}/master-overview/export",
        query_string={"as_of": ov_json["meta"]["as_of"], "source_stamp": ov_json["meta"]["source_stamp"]},
    )
    assert ov_stale.status_code == 409 and ov_stale.get_json()["error"]["code"] == "snapshot_stale"


def test_master_overview_export_checks_request_material_day_across_midnight(env: Tuple[Any, Path]) -> None:
    """A02：总览导出按当次请求日校验核料日，响应头保留原查询 as_of。"""
    client, db_path = env
    with closing(open_test_connection(str(db_path))) as conn:
        conn.execute("UPDATE BatchMaterials SET reviewed_batch_quantity=10 WHERE id=51")
        conn.execute(
            "INSERT INTO BatchMaterialArrivals(requirement_id, arrival_date, qty_micro) VALUES (51, '2026-10-14', 8000000)"
        )
        conn.commit()

    scope_param = json.dumps({"view": "issues", "domain": "material"}, ensure_ascii=False)
    app = client.application
    original_clock = wall_clock(app)
    now = [datetime(2026, 10, 13, 23, 56, 0)]
    install_wall_clock(app, lambda: now[0])
    try:
        # 1) 10 月 13 日 23:56 查询：次日到料尚未生效，缺料 1 行（B-MAT）
        first = client.get(f"{API}/master-overview", query_string={"scope": scope_param})
        assert first.status_code == 200, first.get_json()
        first_json = first.get_json()
        assert len(first_json["data"]["rows"]) == 1
        assert "B-MAT" in first_json["data"]["rows"][0]["evidence"]
        as_of_0 = first_json["meta"]["as_of"]
        stamp_0 = first_json["meta"]["source_stamp"]

        # 2) 同日无写（23:59）：200，导出头保留原查询 as_of，含 B-MAT 1 行
        now[0] = datetime(2026, 10, 13, 23, 59, 0)
        same_day = client.get(
            f"{API}/master-overview/export",
            query_string={"scope": scope_param, "as_of": as_of_0, "source_stamp": stamp_0},
        )
        assert same_day.status_code == 200
        assert same_day.headers["X-Workbench-As-Of"] == as_of_0
        assert same_day.headers["X-Workbench-Row-Count"] == "1"
        assert "B-MAT" in same_day.data.decode("utf-8-sig")

        # 3) 跨日无写（次日 08:00）：21 键修订未变但核料日已变，409 snapshot_stale
        now[0] = datetime(2026, 10, 14, 8, 0, 0)
        next_day_stale = client.get(
            f"{API}/master-overview/export",
            query_string={"scope": scope_param, "as_of": as_of_0, "source_stamp": stamp_0},
        )
        assert next_day_stale.status_code == 409
        assert next_day_stale.get_json()["error"]["code"] == "snapshot_stale"

        # 4) 缺 source_stamp 仍被拒
        missing_stamp = client.get(
            f"{API}/master-overview/export",
            query_string={"scope": scope_param, "as_of": as_of_0},
        )
        assert missing_stamp.status_code == 400 and missing_stamp.get_json()["error"]["code"] == "invalid_input"

        # 5) 刷新重读后重导：200，缺料 1 -> 0，头为刷新时刻
        refreshed = client.get(f"{API}/master-overview", query_string={"scope": scope_param})
        assert refreshed.status_code == 200, refreshed.get_json()
        refreshed_json = refreshed.get_json()
        assert refreshed_json["data"]["rows"] == []
        as_of_1 = refreshed_json["meta"]["as_of"]
        stamp_1 = refreshed_json["meta"]["source_stamp"]
        assert stamp_1 != stamp_0

        re_export = client.get(
            f"{API}/master-overview/export",
            query_string={"scope": scope_param, "as_of": as_of_1, "source_stamp": stamp_1},
        )
        assert re_export.status_code == 200
        assert re_export.headers["X-Workbench-As-Of"] == as_of_1
        assert re_export.headers["X-Workbench-Row-Count"] == "0"
        assert "B-MAT" not in re_export.data.decode("utf-8-sig")
    finally:
        install_wall_clock(app, original_clock)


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
            "input": {"periods": new_periods, "expected_default_revision": ddata["default_revision"]},
        },
    )
    assert save_def.status_code == 200, save_def.get_json()
    assert client.get(f"{API}/calendar/defaults").get_json()["data"]["periods"] == new_periods

    # 2) 无状态月度读取与单日写入
    month = client.get(f"{API}/calendar/month", query_string={"year": 2026, "month": 10})
    assert month.status_code == 200, month.get_json()
    mjson = month.get_json()
    assert set(mjson["meta"]) == {"as_of"}

    day_item = next(d for d in mjson["data"]["days"] if d["date"] == "2026-10-01")
    up = client.post(
        f"{API}/calendar/upsert",
        json={
            "request_key": "wb-suite-b-cal-day-up-01",
            "input": {
                "date": "2026-10-01",
                "fields": WORK_FIELDS,
                "expected_day": _expected_day(day_item),
                "expected_default_revision": mjson["data"]["default_revision"],
            },
        },
    )
    assert up.status_code == 200, up.get_json()
    after_month = client.get(f"{API}/calendar/month", query_string={"year": 2026, "month": 10})
    assert after_month.status_code == 200
    assert next(d for d in after_month.get_json()["data"]["days"] if d["date"] == "2026-10-01")["explicit"] is True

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
    fprev_json = fprev.get_json()
    assert set(fprev_json) == {"ok", "data", "meta"} and set(fprev_json["meta"]) == {"as_of"}
    fp = fprev_json["data"]
    assert fp["can_confirm"] is True and fp["notices"] == [], fp["rows"]
    fconf = client.post(
        f"{API}/calendar-files/work_calendar/confirm",
        json={
            "request_key": "wb-suite-b-cal-file-0001",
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
    assert set(m1_json["meta"]) == {"as_of"}
    caps = m1_json["data"]["capabilities"]
    assert caps["operator.calendar_upsert"] is True and caps["operator.calendar_delete"] is True

    # 单日保存后重读最新月历再清除
    op_day_1 = next(d for d in m1_json["data"]["days"] if d["date"] == "2026-10-05")
    up = client.post(
        f"{API}/entities/operator/{op_ref}/calendar/upsert",
        json={
            "request_key": "wb-suite-b-op-cal-up-001",
            "input": {
                "date": "2026-10-05",
                "fields": WORK_FIELDS,
                "expected_operator_revision": m1_json["data"]["operator_revision"],
                "expected_day": _expected_day(op_day_1),
                "expected_default_revision": m1_json["data"]["default_revision"],
            },
        },
    )
    assert up.status_code == 200, up.get_json()

    m2 = client.get(
        f"{API}/entities/operator/{op_ref}/calendar/month", query_string={"year": 2026, "month": 10}
    ).get_json()
    op_day_2 = next(d for d in m2["data"]["days"] if d["date"] == "2026-10-05")
    assert op_day_2["explicit"] is True
    dl = client.post(
        f"{API}/entities/operator/{op_ref}/calendar/delete",
        json={
            "request_key": "wb-suite-b-op-cal-del-01",
            "input": {
                "date": "2026-10-05",
                "expected_operator_revision": m2["data"]["operator_revision"],
                "expected_day": _expected_day(op_day_2),
                "expected_default_revision": m2["data"]["default_revision"],
            },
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
    assert rp_data["capabilities"] == {"operator.calendar_range": True}
    rc = client.post(
        f"{API}/entities/operator/{op_ref}/calendar/range-confirm",
        json={
            "request_key": "wb-suite-b-op-cal-rng-01",
            "input": {"preview_ref": rp_data["preview_ref"]},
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
        conn.execute("INSERT INTO Materials(material_id, name, spec, unit) VALUES ('MAT-OTHER', '铜棒', 'Φ121', 'kg')")
        conn.commit()
    resp = client.post(f"{API}/entities/material/query", json={"query": "φ120"})
    assert resp.status_code == 200
    data = resp.get_json()["data"]
    assert data["page"]["total"] == 1 and [row["business_code"] for row in data["entities"]] == ["MAT-SEED"]


def test_c01_overview_schedulable_hours_c06_notes_and_x05_span_admission(env: Tuple[Any, Path]) -> None:
    import json

    client, _ = env
    # C01：有 8h 工作时段但普通件与急件均不允许的全局日历日，总览「实际工作时段」照显，「可排工时（小时）」为 0。
    month = client.get(f"{API}/calendar/month", query_string={"year": 2026, "month": 12}).get_json()
    target = next(d for d in month["data"]["days"] if d["date"] == "2026-12-03")
    saved = client.post(
        f"{API}/calendar/upsert",
        json={
            "request_key": "wb-suite-b-c01-blocked-day",
            "input": {
                "date": "2026-12-03",
                "expected_day": _expected_day(target),
                "expected_default_revision": month["data"]["default_revision"],
                "fields": {
                    "type": "work",
                    "periods": [{"start": "08:00", "end": "16:00", "day_offset": 0}],
                    "eff": 100,
                    "allowNormal": "no",
                    "allowUrgent": "no",
                },
            },
        },
    )
    assert saved.status_code == 200, saved.get_json()
    scope_json = json.dumps({"view": "entities", "domain": "calendar"})
    ov = client.get(f"{API}/master-overview", query_string={"scope": scope_json}).get_json()
    cal_row = next(r for r in ov["data"]["rows"] if r["business_code"] == "2026-12-03")
    detail = client.get(
        f"{API}/master-overview/entities/calendar/{cal_row['ref']}",
        query_string={
            "scope": scope_json,
            "section": "fields",
        },
    ).get_json()
    fields_by_label = {item["label"]: item["value"] for item in detail["data"]["rows"]}
    assert fields_by_label["实际工作时段"] == "08:00 至 16:00"
    assert fields_by_label["可排工时（小时）"] == "0" or fields_by_label["可排工时（小时）"] == 0

    # C06：全局日历文件导入有工时全禁排 / 零工时工作日，预检均允许确认并给出收紧提示（标明前夜跨入与个人安排另计）。
    c06_headers = (
        "日期",
        "类型",
        "班次开始",
        "班次结束",
        "工作时段数",
        "效率（%）",
        "允许普通件",
        "允许急件",
        "备注",
    )
    c06_csv = _csv_bytes(
        c06_headers,
        [
            ["2026-12-04", "工作日", "08:00", "16:00", "", "100", "否", "否", "blocked"],
            ["2026-12-05", "工作日", "", "", "0", "100", "是", "是", "zero"],
        ],
    )
    c06_prev = client.post(
        f"{API}/calendar-files/work_calendar/preview",
        data={"file": (BytesIO(c06_csv), "c06.csv"), "format": "csv", "mode": "upsert"},
        content_type="multipart/form-data",
    )
    assert c06_prev.status_code == 200, c06_prev.get_json()
    c06_data = c06_prev.get_json()["data"]
    assert c06_data["can_confirm"] is True
    rows = c06_data["rows"]
    assert sorted(row["business_code"] for row in rows) == ["2026-12-04", "2026-12-05"]
    for row in rows:
        assert row["requires_confirmation"] is True
        joined = "".join(row["notes"])
        assert "前夜跨入" in joined and "个人安排" in joined

    # X05：个人日历文件跨度超 1096 天且含未知工号/其他列错，在静态准入层稳定返回 422（不在 200/422 间漂移）。
    op_tpl = client.get(f"{API}/calendar-files/operator_calendar/template", query_string={"format": "csv"})
    op_headers = tuple(next(csv.reader(StringIO(op_tpl.data.decode("utf-8-sig")))))
    span_csv = _csv_bytes(
        op_headers,
        [
            ["NO-SUCH-OP", "2026-01-01", "工作日", "08:00", "16:00", "100", "是", "是", "unknown-op"],
            ["O1", "2030-01-01", "工作日", "08:00", "16:00", "bad-eff", "是", "是", "over-span"],
        ],
    )
    span_prev = client.post(
        f"{API}/calendar-files/operator_calendar/preview",
        data={"file": (BytesIO(span_csv), "span.csv"), "format": "csv", "mode": "upsert"},
        content_type="multipart/form-data",
    )
    assert span_prev.status_code == 422, span_prev.get_json()
    assert "超过 1096 天" in span_prev.get_json()["error"]["message"]


def _xlsx_text_bytes(headers: Tuple[str, ...], rows: List[List[str]]) -> bytes:
    import openpyxl

    wb = openpyxl.Workbook()
    try:
        ws = wb.active
        assert ws is not None
        ws.append(list(headers))
        for row in rows:
            ws.append(row)
            for col_idx in range(1, len(row) + 1):
                cell = ws.cell(row=ws.max_row, column=col_idx)
                cell.data_type = "s"
                cell.number_format = "@"
        buf = BytesIO()
        wb.save(buf)
        return buf.getvalue()
    finally:
        wb.close()


def test_n12_material_stock_allows_scientific_notation_while_process_and_supplier_reject_in_lexer(
    env: Tuple[Any, Path],
) -> None:
    client, db_path = env
    mat_headers = ("物料编号", "名称", "规格", "单位", "库存数量")

    # 1) 物料 CSV 导入允许科学记数法库存文本（1e2 -> 100.0, 1e-5 -> 0.00001）。
    mat_csv = _csv_bytes(
        mat_headers,
        [
            ["MAT-SCI-CSV-1", "科学正指数CSV", "D10", "kg", "1e2"],
            ["MAT-SCI-CSV-2", "科学负指数CSV", "D10", "kg", "1e-5"],
        ],
    )
    csv_prev = client.post(
        f"{API}/imports/material/preview",
        data={"file": (BytesIO(mat_csv), "mat_sci.csv"), "format": "csv", "mode": "upsert"},
        content_type="multipart/form-data",
    )
    assert csv_prev.status_code == 200, csv_prev.get_json()
    csv_data = csv_prev.get_json()["data"]
    assert csv_data["can_confirm"] is True, csv_data["rows"]
    csv_conf = client.post(
        f"{API}/imports/material/confirm",
        json={
            "request_key": "wb-suite-b-n12-mat-csv-01",
            "input": {"preview_ref": csv_data["preview_ref"]},
        },
    )
    assert csv_conf.status_code == 200, csv_conf.get_json()

    # 2) 物料文本格 XLSX 导入同样保留科学记数法库存文本能力。
    mat_xlsx = _xlsx_text_bytes(
        mat_headers,
        [
            ["MAT-SCI-XLSX-1", "科学正指数XLSX", "D10", "kg", "1e2"],
            ["MAT-SCI-XLSX-2", "科学负指数XLSX", "D10", "kg", "1e-5"],
        ],
    )
    xlsx_prev = client.post(
        f"{API}/imports/material/preview",
        data={"file": (BytesIO(mat_xlsx), "mat_sci.xlsx"), "format": "xlsx", "mode": "upsert"},
        content_type="multipart/form-data",
    )
    assert xlsx_prev.status_code == 200, xlsx_prev.get_json()
    xlsx_data = xlsx_prev.get_json()["data"]
    assert xlsx_data["can_confirm"] is True, xlsx_data["rows"]
    xlsx_conf = client.post(
        f"{API}/imports/material/confirm",
        json={
            "request_key": "wb-suite-b-n12-mat-xlsx-01",
            "input": {"preview_ref": xlsx_data["preview_ref"]},
        },
    )
    assert xlsx_conf.status_code == 200, xlsx_conf.get_json()

    for code, expected in (
        ("MAT-SCI-CSV-1", 100.0),
        ("MAT-SCI-CSV-2", 0.00001),
        ("MAT-SCI-XLSX-1", 100.0),
        ("MAT-SCI-XLSX-2", 0.00001),
    ):
        ref = _ref(db_path, "material", code)
        detail = client.get(f"{API}/entities/material/{ref}").get_json()["data"]
        assert detail["fields"]["stock_qty"] == pytest.approx(expected, rel=0, abs=1e-12)

    # 3) 工艺工时 CSV 科学记数法文本在词法层（process/file_values.py）即被拒绝。
    hours_csv = _csv_bytes(
        ("图号", "工序", "工种", "归属", "换型时间（小时）", "单件工时（小时）"),
        [["P1", "1", "车削", "自制", "0.5", "1e2"]],
    )
    hours_prev = client.post(
        f"{API}/process-files/hours/preview",
        data={"file": (BytesIO(hours_csv), "hours_sci.csv"), "format": "csv", "mode": "upsert"},
        content_type="multipart/form-data",
    )
    assert hours_prev.status_code == 200, hours_prev.get_json()
    hours_data = hours_prev.get_json()["data"]
    assert hours_data["can_confirm"] is False
    hours_errors = [err for row in hours_data["rows"] for err in row["errors"] if err["field"] == "unit_hours"]
    assert len(hours_errors) == 1
    assert hours_errors[0]["message"] == "单件工时（小时）必须是有限数字，不能填 TRUE、FALSE、单位或带千分位逗号。"

    # 4) 供应商默认周期 CSV 科学记数法文本在词法层（facts/file_codec.py）即被拒绝。
    sup_csv = _csv_bytes(
        ("编号", "名称", "状态", "默认周期"),
        [["SUP-SCI-1", "科学记数法厂", "启用", "1e2"]],
    )
    sup_prev = client.post(
        f"{API}/imports/supplier/preview",
        data={"file": (BytesIO(sup_csv), "sup_sci.csv"), "format": "csv", "mode": "upsert"},
        content_type="multipart/form-data",
    )
    assert sup_prev.status_code == 200, sup_prev.get_json()
    sup_data = sup_prev.get_json()["data"]
    assert sup_data["can_confirm"] is False
    sup_errors = [err for row in sup_data["rows"] for err in row["errors"] if err["field"] == "default_days"]
    assert len(sup_errors) == 1
    assert sup_errors[0]["message"] == "这个格子只能填数字，不能带单位、是或否、千分位逗号，没有导入。请改成纯数字。"


def test_y03_sample_injector_reuses_global_calendar_month_basis(env: Tuple[Any, Path]) -> None:
    from web.sample_suite.sample_injection import SampleInjector

    client, db_path = env
    op_ref = _ref(db_path, "operator", "O1")
    get_paths: List[str] = []
    commands: List[Tuple[str, Any]] = []
    seq = 0

    class FlaskSampleClient:
        def get(self, path: str) -> Any:
            get_paths.append(path)
            resp = client.get(path)
            body = resp.get_json()
            assert resp.status_code == 200 and body["ok"] is True, (path, resp.status_code, body)
            return body["data"]

        def command_plain(self, path: str, payload: Any) -> Any:
            nonlocal seq
            seq += 1
            commands.append((path, payload))
            resp = client.post(
                path,
                json={
                    "request_key": f"wb-suite-b-y03-{seq:04d}",
                    "input": payload,
                },
            )
            body = resp.get_json()
            assert resp.status_code == 200 and body["ok"] is True, (path, resp.status_code, body)
            return body

    injector = SampleInjector(FlaskSampleClient(), None, {})
    injector.refs["operator"]["O1"] = op_ref
    for month_num in (1, 2, 3, 4):
        for day_num in range(1, 21):
            assert (
                injector.calendar({"date": f"2026-{month_num:02d}-{day_num:02d}", "fields": WORK_FIELDS}) == "committed"
            )
    # 80 天分布在 4 个月：仅发 4 次真实月度 GET，80 条命令携带对应 expected_day 与 default_revision 全数经真路由落库。
    assert len(get_paths) == 4
    assert len(commands) == 80
    assert commands[0][1]["date"] == "2026-01-01" and commands[0][1]["expected_day"] is None
    assert commands[-1][1]["date"] == "2026-04-20"
    # 同日再次以相同班次提交：必须重新 GET 刷新单日基线（总 GET=5），且真路由比对后返回 unchanged。
    assert injector.calendar({"date": "2026-01-01", "fields": WORK_FIELDS}) == "unchanged"
    assert len(get_paths) == 5
    # 个人日历每次单独 GET 当月基线，经真路由写入并返回 committed。
    assert (
        injector.calendar({"operator_code": "O1", "date": "2026-01-02", "fields": WORK_FIELDS}, operator=True)
        == "committed"
    )
    assert (
        injector.calendar({"operator_code": "O1", "date": "2026-01-03", "fields": WORK_FIELDS}, operator=True)
        == "committed"
    )
    assert len(get_paths) == 7
    with closing(open_test_connection(str(db_path))) as conn:
        global_count = conn.execute(
            "SELECT COUNT(*) FROM WorkCalendar WHERE date BETWEEN '2026-01-01' AND '2026-04-20'"
        ).fetchone()[0]
        op_count = conn.execute(
            "SELECT COUNT(*) FROM OperatorCalendar WHERE operator_id='O1' AND date IN ('2026-01-02', '2026-01-03')"
        ).fetchone()[0]
    assert global_count == 80 and op_count == 2


def test_r2_calendar_clear_and_recreate_aba_rejected_by_expected_day(env: Tuple[Any, Path]) -> None:
    """R2-#1：单日新建 -> 清除 -> 同日重建（revision 回到 1 但 calendar_ref 已换新），旧 expected_day 必须 409 stale_write。"""
    client, _ = env
    day_str = "2026-10-08"

    def _read_day() -> Tuple[Dict[str, Any], int]:
        m = client.get(f"{API}/calendar/month", query_string={"year": 2026, "month": 10}).get_json()["data"]
        return next(d for d in m["days"] if d["date"] == day_str), m["default_revision"]

    d0, def_rev = _read_day()
    assert _expected_day(d0) is None
    assert (
        client.post(
            f"{API}/calendar/upsert",
            json={
                "request_key": "wb-r2-aba-create-01",
                "input": {
                    "date": day_str,
                    "fields": WORK_FIELDS,
                    "expected_day": None,
                    "expected_default_revision": def_rev,
                },
            },
        ).status_code
        == 200
    )
    d1, def_rev = _read_day()
    stale_expected = _expected_day(d1)
    assert stale_expected is not None and stale_expected["revision"] == 1

    assert (
        client.post(
            f"{API}/calendar/delete",
            json={
                "request_key": "wb-r2-aba-delete-01",
                "input": {
                    "date": day_str,
                    "expected_day": stale_expected,
                    "expected_default_revision": def_rev,
                },
            },
        ).status_code
        == 200
    )
    d_cleared, def_rev = _read_day()
    assert _expected_day(d_cleared) is None

    assert (
        client.post(
            f"{API}/calendar/upsert",
            json={
                "request_key": "wb-r2-aba-recreate-01",
                "input": {
                    "date": day_str,
                    "fields": {**WORK_FIELDS, "note": "recreated"},
                    "expected_day": None,
                    "expected_default_revision": def_rev,
                },
            },
        ).status_code
        == 200
    )
    d2, def_rev = _read_day()
    fresh_expected = _expected_day(d2)
    assert fresh_expected is not None and fresh_expected["revision"] == 1
    assert fresh_expected["calendar_ref"] != stale_expected["calendar_ref"]

    stale_resp = client.post(
        f"{API}/calendar/upsert",
        json={
            "request_key": "wb-r2-aba-stale-up-01",
            "input": {
                "date": day_str,
                "fields": {**WORK_FIELDS, "note": "stale-overwrite"},
                "expected_day": stale_expected,
                "expected_default_revision": def_rev,
            },
        },
    )
    assert stale_resp.status_code == 409 and stale_resp.get_json()["error"]["code"] == "stale_write"

    fresh_resp = client.post(
        f"{API}/calendar/upsert",
        json={
            "request_key": "wb-r2-aba-fresh-up-01",
            "input": {
                "date": day_str,
                "fields": {**WORK_FIELDS, "note": "fresh-update"},
                "expected_day": fresh_expected,
                "expected_default_revision": def_rev,
            },
        },
    )
    assert fresh_resp.status_code == 200, fresh_resp.get_json()
