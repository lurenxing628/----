"""全局工作日历导入预检保持只读，确认写入一次并复用回执。"""

import json
import sqlite3
from contextlib import closing
from io import BytesIO

import pytest

from tests.workbench.calendar_file_support import HEADERS, file_bytes

BASE = "/api/workbench/v1/calendar-files"
PERIOD_HEADERS = ["工作时段数"] + ["第" + str(index) + "段" + field for index in range(2, 9) for field in ("开始", "结束", "开始日期")]
KIND = "work_calendar"
DAY = "2026-10-01"
OTHER = "2026-10-02"


@pytest.fixture(name="client")
def calendar_file_client(db_env):
    from app import create_app

    app = create_app()
    rules = {rule.rule for rule in app.url_map.iter_rules()}
    assert BASE + "/<kind>/preview" in rules and BASE + "/<kind>/export-preview" in rules
    client = app.test_client()
    # 第一次读库的请求会补写排产配置等默认行。先跑一次只读的预检把这些补完，之后的整库快照才有可比性。
    preview_ok(client, [(DAY, "工作日", "08:00", "16:00", "", "", "", "")])
    return client


def database(client):
    conn = sqlite3.connect(client.application.config["DATABASE_PATH"])
    conn.row_factory = sqlite3.Row
    return closing(conn)


def snapshot(client):
    with database(client) as conn:
        return [line for line in conn.iterdump() if not line.startswith('INSERT INTO "OperationLogs"')]


def days(client):
    from core.models.calendar_periods import decode_period_facts

    with database(client) as conn:
        return {row["date"]: (row["day_type"], decode_period_facts(row["periods_json"]).hours)
                for row in conn.execute("SELECT * FROM WorkCalendar")}


def preview_ok(client, rows, fmt="csv", headers=HEADERS, number_formats=()):
    content = file_bytes(rows, fmt, headers=headers, number_formats=number_formats)
    fields = {"file": (BytesIO(content), "calendar." + fmt), "format": fmt, "mode": "upsert"}
    response = client.post(BASE + "/" + KIND + "/preview", data=fields, content_type="multipart/form-data")
    assert response.status_code == 200, response.get_data(as_text=True)
    return response.get_json()["data"]


def confirm(client, preview, key="calendar-file-request-00001"):
    return client.post(BASE + "/" + KIND + "/confirm", json={
        "request_key": key, "write_token": preview["write_context"]["write_token"],
        "input": {"preview_ref": preview["preview_ref"]}})


def test_preview_does_not_write_and_confirm_commits_once(client, monkeypatch):
    preview = preview_ok(client, [(DAY, "工作日", "08:00", "16:00", "100", "是", "是", "调休"),
                                  (OTHER, "假期", "", "", "", "否", "否", "")])
    # 只比日历表：应用启动后还会陆续补建与本功能无关的表和触发器，整库快照在首几次请求间本来就会变。
    assert days(client) == {}
    assert preview["operation"] == KIND + ".import"
    assert preview["can_confirm"] and preview["mode"] == "upsert"
    assert [row["result"] for row in preview["rows"]] == ["new", "new"]
    assert [item["label"] for item in preview["columns"]] == list(HEADERS) + PERIOD_HEADERS + ["可排工时（小时）（只读）"]
    assert "entity_key" not in json.dumps(preview) and "revision" not in json.dumps(preview)

    from core.services.scheduler.calendar.admin import CalendarAdmin
    from core.services.workbench.resource.calendar_files import files as cal_files_mod
    from data.repositories.workbench_calendar_query_repo import WorkbenchCalendarQueryRepository

    built, build = [], CalendarAdmin.build_work_calendar_from_payload

    def build_once(self, *args, **kwargs):
        model = build(self, *args, **kwargs)
        built.append(model)
        return model

    def no_receipt_refs(*args):
        raise AssertionError("File receipts do not consume permanent calendar refs")

    def no_confirm_cell_reparse(*args, **kwargs):
        raise AssertionError("confirm_import must reuse PreparedCalendarRow without re-parsing file cells")

    monkeypatch.setattr(CalendarAdmin, "build_work_calendar_from_payload", build_once)
    monkeypatch.setattr(WorkbenchCalendarQueryRepository, "created_refs", no_receipt_refs)
    monkeypatch.setattr(cal_files_mod, "admit_period_columns", no_confirm_cell_reparse)
    monkeypatch.setattr(cal_files_mod, "operator_clock", no_confirm_cell_reparse)
    first = confirm(client, preview)
    assert len(built) == 2
    assert first.status_code == 200, first.get_data(as_text=True)
    assert first.get_json()["result"] == "committed"
    assert days(client) == {DAY: ("workday", 8.0), OTHER: ("holiday", 0.0)}

    after = snapshot(client)
    replay = confirm(client, preview)
    assert replay.status_code == 200 and replay.get_json()["replayed"] is True
    assert snapshot(client) == after


def test_zero_hour_workday_preview_notes_the_fact_and_requires_confirmation(client):
    row, = preview_ok(
        client,
        [(OTHER, "工作日", "", "", "", "是", "是", "", "0")],
        headers=HEADERS + ("工作时段数",),
    )["rows"]
    assert row["result"] == "new" and row["requires_confirmation"] is True
    assert [note for note in row["notes"] if "可排工时是 0" in note] == [
        "这一天是工作日，但可排工时是 0，排产时一道工序也排不进来。要上班请填班次起止或工作时段；要休息请把类型填成「假期」。"]
    worked, = preview_ok(client, [(OTHER, "工作日", "08:00", "16:00", "", "是", "是", "")])["rows"]
    assert not any("可排工时是 0" in note for note in worked["notes"])


def test_holiday_turned_workday_must_state_periods_in_global_file(client):
    preview = preview_ok(client, [(DAY, "假期", "", "", "", "否", "否", "国庆")])
    assert confirm(client, preview, key="calendar-file-holiday-setup").status_code == 200

    # 只改类型、工作时段留空：这一行不导入，错误落在该填的班次开始列。
    omitted = preview_ok(client, [(DAY, "工作日", "", "", "", "", "", "")])
    row, = omitted["rows"]
    assert omitted["can_confirm"] is False and row["result"] == "rejected"
    assert [(err["field"], err["message"]) for err in row["errors"]] == [
        ("shift_start", DAY + " 原来是假期或休息日，改成工作日时请填写工作时段。")]

    # 类型留空仍是假期，不算改回工作日；只改备注照常。
    kept, = preview_ok(client, [(DAY, "", "", "", "", "", "", "只改备注")])["rows"]
    assert kept["result"] == "update" and kept["after"]["day_type"] == "假期"

    # 工作时段数填 0 是明确的零工时工作日，放行并提醒确认。
    zero, = preview_ok(client, [(DAY, "工作日", "", "", "", "", "", "", "0")], headers=HEADERS + ("工作时段数",))["rows"]
    assert zero["result"] == "update" and zero["after"]["shift_hours"] == "0" and zero["requires_confirmation"] is True
    assert any("可排工时是 0" in note for note in zero["notes"])

    # 填了班次起止就按所填保存；没存过的日期留空仍取默认时段。
    filled, = preview_ok(client, [(DAY, "工作日", "09:00", "17:00", "", "是", "是", "")])["rows"]
    assert filled["result"] == "update" and filled["after"]["shift_hours"] == "8"
    fresh, = preview_ok(client, [(OTHER, "工作日", "", "", "", "", "", "")])["rows"]
    assert fresh["result"] == "new" and fresh["after"]["period_count"] == "2"


def test_xlsx_shift_clock_cell_shown_as_elapsed_duration_is_rejected_by_preview_and_confirm(client):
    """班次起止按 Excel 实际生效的那段格式认：h:mm 显示 12:00 的 0.5 是中午 12 点，照常预检通过；
    [=0]"-";[h]:mm 显示 12:00 的 0.5 是累计 12 小时，不是一天里的时刻，预检和确认都拒绝，库不动。"""
    row = (DAY, "工作日", 0.5, 16 / 24, "", "", "", "")
    clock, = preview_ok(client, [row], fmt="xlsx", number_formats=(("班次开始", "h:mm"), ("班次结束", "h:mm")))["rows"]
    assert clock["result"] == "new"
    assert (clock["after"]["shift_start"], clock["after"]["shift_end"], clock["after"]["shift_hours"]) == (
        "12:00", "16:00", "4")

    preview = preview_ok(client, [row], fmt="xlsx",
                         number_formats=(("班次开始", '[=0]"-";[h]:mm'), ("班次结束", "h:mm")))
    elapsed, = preview["rows"]
    assert preview["can_confirm"] is False and elapsed["result"] == "rejected"
    assert [(err["field"], err["message"]) for err in elapsed["errors"]] == [
        ("shift_start", "时刻必须填成 08:00 这样的 24 小时制，分钟到分为止。")]
    response = confirm(client, preview, key="calendar-file-elapsed-shift-start")
    assert response.status_code == 409, response.get_data(as_text=True)
    assert response.get_json()["error"]["code"] == "constraint_conflict"
    assert days(client) == {}


@pytest.mark.parametrize(("dates", "paths", "message"), [
    (("2026-10-1", "2026-13-01"), ["range.start_date", "range.end_date"], "日期范围必须填成 2026-10-01 这样的年月日，没有开始下载。"),
    ((DAY, "2026-02-30"), ["range.end_date"], "日期范围必须填成 2026-10-01 这样的年月日，没有开始下载。"),
    ((OTHER, DAY), ["range.end_date"], "结束日期不能早于开始日期，没有开始下载。请重新选择范围。"),
    (("2026-01-01", "2029-01-01"), ["range.end_date"], "一次最多处理 1096 天，没有开始下载。请把范围缩小后重试。"),
], ids=["shape", "missing-day", "reversed", "over-range"])
def test_export_range_rejection_stays_400_and_points_at_the_range_dates(client, dates, paths, message):
    before = snapshot(client)
    response = client.post(BASE + "/" + KIND + "/export-preview",
                           json={"range": {"start_date": dates[0], "end_date": dates[1]}})
    assert response.status_code == 400, response.get_data(as_text=True)
    error = response.get_json()["error"]
    assert (error["code"], error["message"]) == ("invalid_input", message)
    assert error["fields"] == [{"path": path, "message": message} for path in paths]
    assert snapshot(client) == before


def test_stored_calendar_csv_roundtrip_without_false_diff(client):
    preview = preview_ok(client, [(DAY, "工作日", "08:00", "16:00", "100", "是", "是", "初值")])
    assert confirm(client, preview, key="calendar-file-roundtrip-setup").status_code == 200

    export_prev = client.post(
        BASE + "/" + KIND + "/export-preview",
        json={"range": {"start_date": DAY, "end_date": DAY}},
    )
    assert export_prev.status_code == 200, export_prev.get_data(as_text=True)
    export_ref = export_prev.get_json()["data"]["export_ref"]
    exported = client.get(
        BASE + "/" + KIND + "/export",
        query_string={"export_ref": export_ref, "format": "csv"},
    )
    assert exported.status_code == 200, exported.get_data(as_text=True)

    roundtrip_resp = client.post(
        BASE + "/" + KIND + "/preview",
        data={"file": (BytesIO(exported.data), "calendar.csv"), "format": "csv", "mode": "upsert"},
        content_type="multipart/form-data",
    )
    assert roundtrip_resp.status_code == 200, roundtrip_resp.get_data(as_text=True)
    roundtrip = roundtrip_resp.get_json()["data"]
    row, = roundtrip["rows"]
    assert row["errors"] == [] and row["result"] == "unchanged" and row["changes"] == {}
    assert roundtrip["can_confirm"] is True
    assert row["before"]["shift_start"] == row["after"]["shift_start"] == "08:00"

    same_defaults = preview_ok(client, [(DAY, "工作日", "08:00", "16:00", "100", "是", "是", "带默认同值改备注")])
    assert same_defaults["can_confirm"] is True
    same_defaults_row, = same_defaults["rows"]
    assert same_defaults_row["errors"] == [] and same_defaults_row["result"] == "update"
    assert same_defaults_row["before"]["shift_start"] == same_defaults_row["after"]["shift_start"] == "08:00"
    assert same_defaults_row["changes"] == {"remark": {"before": "初值", "after": "带默认同值改备注"}}

    remark_only = preview_ok(client, [(DAY, "", "", "", "", "", "", "只改备注")])
    assert remark_only["can_confirm"] is True
    updated_row, = remark_only["rows"]
    assert updated_row["errors"] == [] and updated_row["result"] == "update"
    assert updated_row["before"]["shift_start"] == updated_row["after"]["shift_start"] == "08:00"
    assert updated_row["changes"] == {"remark": {"before": "初值", "after": "只改备注"}}

    hours_and_eff = preview_ok(client, [(DAY, "", "08:00", "12:00", "80", "", "", "")])
    assert hours_and_eff["can_confirm"] is True
    hours_row, = hours_and_eff["rows"]
    assert hours_row["errors"] == [] and hours_row["result"] == "update"
    assert hours_row["after"]["shift_hours"] == "4" and hours_row["after"]["efficiency"] == "80"

    with database(client) as conn:
        conn.execute("INSERT INTO Operators(operator_id,name) VALUES ('OP-CSV','张三')")
        conn.execute(
            "INSERT INTO OperatorCalendar(operator_id,date,day_type,efficiency,allow_normal,allow_urgent,remark,periods_json) "
            "VALUES ('OP-CSV',?,'workday',1,'yes','yes',NULL,'[{\"start\":\"08:00\",\"end\":\"12:00\",\"day_offset\":0}]')",
            (DAY,),
        )
        conn.commit()
        from datetime import datetime

        from core.infrastructure.transaction import TransactionManager
        from core.services.workbench.resource.operator_calendars import WorkbenchOperatorCalendarService

        with TransactionManager(conn).transaction():
            month = WorkbenchOperatorCalendarService(conn, "OP-CSV").month(2026, 10, as_of=datetime(2026, 10, 1))
            assert month["stats"]["work_days"] == 1
    op_export_prev = client.post(
        BASE + "/operator_calendar/export-preview",
        json={"range": {"start_date": DAY, "end_date": DAY}},
    )
    assert op_export_prev.status_code == 200, op_export_prev.get_data(as_text=True)
    op_exported = client.get(
        BASE + "/operator_calendar/export",
        query_string={"export_ref": op_export_prev.get_json()["data"]["export_ref"], "format": "csv"},
    )
    assert op_exported.status_code == 200, op_exported.get_data(as_text=True)
    op_roundtrip_resp = client.post(
        BASE + "/operator_calendar/preview",
        data={"file": (BytesIO(op_exported.data), "operator_calendar.csv"), "format": "csv", "mode": "upsert"},
        content_type="multipart/form-data",
    )
    assert op_roundtrip_resp.status_code == 200, op_roundtrip_resp.get_data(as_text=True)
    op_roundtrip = op_roundtrip_resp.get_json()["data"]
    op_row, = op_roundtrip["rows"]
    assert op_roundtrip["can_confirm"] is True
    assert op_row["errors"] == [] and op_row["result"] == "unchanged"
    assert op_row["changes"] == {} and op_row["requires_confirmation"] is False
    assert op_row["before"]["shift_end"] == op_row["after"]["shift_end"] == "12:00"
    op_remark_resp = client.post(
        BASE + "/operator_calendar/preview",
        data={
            "file": (BytesIO(file_bytes([("OP-CSV", DAY, "仅改备注")], headers=("工号", "日期", "备注"))), "operator_calendar.csv"),
            "format": "csv",
            "mode": "upsert",
        },
        content_type="multipart/form-data",
    )
    assert op_remark_resp.status_code == 200, op_remark_resp.get_data(as_text=True)
    op_remark = op_remark_resp.get_json()["data"]
    assert op_remark["can_confirm"] is True
    assert op_remark["rows"][0]["result"] == "update"
    assert op_remark["rows"][0]["changes"] == {"remark": {"before": None, "after": "仅改备注"}}


def test_operator_zero_hour_workday_roundtrip_and_fullwidth_clock_rejected(client):
    from core.errors import ValidationError
    from core.models.calendar_periods import admit_periods

    with pytest.raises(ValidationError):
        admit_periods([{"start": "1０:00", "end": "11:00", "day_offset": 0}])

    with database(client) as conn:
        conn.execute("INSERT INTO Operators(operator_id,name) VALUES ('OP-ZERO','李四')")
        conn.commit()

    create_bytes = file_bytes(
        [("OP-ZERO", DAY, "工作日", "0", "零工时工作日")],
        headers=("工号", "日期", "类型", "工作时段数", "备注"),
    )
    create_resp = client.post(
        BASE + "/operator_calendar/preview",
        data={"file": (BytesIO(create_bytes), "operator_calendar.csv"), "format": "csv", "mode": "upsert"},
        content_type="multipart/form-data",
    )
    assert create_resp.status_code == 200, create_resp.get_data(as_text=True)
    create_prev = create_resp.get_json()["data"]
    assert create_prev["can_confirm"] is True
    assert create_prev["rows"][0]["after"]["shift_hours"] == "0"
    assert create_prev["rows"][0]["requires_confirmation"] is True
    assert [note for note in create_prev["rows"][0]["notes"] if "可排工时是 0" in note] == [
        "这一天是工作日，但可排工时是 0，排产时这个人一道工序也排不进来。要上班请填班次起止或工作时段；要休息请把类型填成「假期」。"]
    confirmed_create = client.post(
        BASE + "/operator_calendar/confirm",
        json={
            "request_key": "op-zero-create-00001",
            "write_token": create_prev["write_context"]["write_token"],
            "input": {"preview_ref": create_prev["preview_ref"]},
        },
    )
    assert confirmed_create.status_code == 200, confirmed_create.get_data(as_text=True)

    remark_bytes = file_bytes(
        [("OP-ZERO", DAY, "零工时仅改备注")],
        headers=("工号", "日期", "备注"),
    )
    remark_resp = client.post(
        BASE + "/operator_calendar/preview",
        data={"file": (BytesIO(remark_bytes), "operator_calendar.csv"), "format": "csv", "mode": "upsert"},
        content_type="multipart/form-data",
    )
    assert remark_resp.status_code == 200, remark_resp.get_data(as_text=True)
    remark_prev = remark_resp.get_json()["data"]
    remark_row, = remark_prev["rows"]
    assert remark_prev["can_confirm"] is True and remark_row["result"] == "update"
    assert remark_row["after"]["shift_hours"] == "0"
    assert remark_row["changes"] == {"remark": {"before": "零工时工作日", "after": "零工时仅改备注"}}
    confirmed_remark = client.post(
        BASE + "/operator_calendar/confirm",
        json={
            "request_key": "op-zero-remark-00002",
            "write_token": remark_prev["write_context"]["write_token"],
            "input": {"preview_ref": remark_prev["preview_ref"]},
        },
    )
    assert confirmed_remark.status_code == 200, confirmed_remark.get_data(as_text=True)
    with database(client) as conn:
        stored = conn.execute(
            "SELECT periods_json, remark FROM OperatorCalendar WHERE operator_id='OP-ZERO' AND date=?",
            (DAY,),
        ).fetchone()
    assert (stored["periods_json"], stored["remark"]) == ("[]", "零工时仅改备注")

    export_prev = client.post(
        BASE + "/operator_calendar/export-preview",
        json={"range": {"start_date": DAY, "end_date": DAY}},
    )
    assert export_prev.status_code == 200
    exported_zero = client.get(
        BASE + "/operator_calendar/export",
        query_string={"export_ref": export_prev.get_json()["data"]["export_ref"], "format": "csv"},
    )
    assert exported_zero.status_code == 200
    zero_roundtrip_resp = client.post(
        BASE + "/operator_calendar/preview",
        data={"file": (BytesIO(exported_zero.data), "operator_calendar.csv"), "format": "csv", "mode": "upsert"},
        content_type="multipart/form-data",
    )
    assert zero_roundtrip_resp.status_code == 200
    zero_roundtrip = zero_roundtrip_resp.get_json()["data"]
    assert zero_roundtrip["can_confirm"] is True
    assert zero_roundtrip["rows"][0]["result"] == "unchanged" and zero_roundtrip["rows"][0]["changes"] == {}

    with database(client) as conn:
        conn.execute(
            "INSERT INTO OperatorCalendar(operator_id,date,day_type,efficiency,allow_normal,allow_urgent,remark,periods_json) "
            "VALUES ('OP-ZERO',?,'holiday',1,'no','no',NULL,'[]')",
            (OTHER,),
        )
        conn.commit()
    holiday_to_work_resp = client.post(
        BASE + "/operator_calendar/preview",
        data={
            "file": (BytesIO(file_bytes([("OP-ZERO", OTHER, "工作日")], headers=("工号", "日期", "类型"))), "operator_calendar.csv"),
            "format": "csv",
            "mode": "upsert",
        },
        content_type="multipart/form-data",
    )
    assert holiday_to_work_resp.status_code == 200, holiday_to_work_resp.get_data(as_text=True)
    holiday_to_work = holiday_to_work_resp.get_json()["data"]
    holiday_row, = holiday_to_work["rows"]
    assert holiday_to_work["can_confirm"] is False and holiday_row["result"] == "rejected"
    assert [(err["field"], err["message"]) for err in holiday_row["errors"]] == [
        ("shift_start", OTHER + " 原来是假期或休息日，改成工作日时请填写工作时段。")]

    # 工作时段数填 0 是明确的零工时工作日；填了时段就按所填保存。
    explicit_zero_resp = client.post(
        BASE + "/operator_calendar/preview",
        data={
            "file": (BytesIO(file_bytes([("OP-ZERO", OTHER, "工作日", "0")], headers=("工号", "日期", "类型", "工作时段数"))),
                     "operator_calendar.csv"),
            "format": "csv",
            "mode": "upsert",
        },
        content_type="multipart/form-data",
    )
    explicit_zero_row, = explicit_zero_resp.get_json()["data"]["rows"]
    assert explicit_zero_row["result"] == "update" and explicit_zero_row["after"]["shift_hours"] == "0"
    assert any("可排工时是 0" in note for note in explicit_zero_row["notes"])
    filled_resp = client.post(
        BASE + "/operator_calendar/preview",
        data={
            "file": (BytesIO(file_bytes([("OP-ZERO", OTHER, "工作日", "09:00", "17:00")],
                                        headers=("工号", "日期", "类型", "班次开始", "班次结束"))),
                     "operator_calendar.csv"),
            "format": "csv",
            "mode": "upsert",
        },
        content_type="multipart/form-data",
    )
    filled_row, = filled_resp.get_json()["data"]["rows"]
    assert filled_row["result"] == "update" and filled_row["after"]["shift_hours"] == "8"

    new_work_without_periods_resp = client.post(
        BASE + "/operator_calendar/preview",
        data={
            "file": (BytesIO(file_bytes([("OP-ZERO", "2026-10-03", "工作日")], headers=("工号", "日期", "类型"))), "operator_calendar.csv"),
            "format": "csv",
            "mode": "upsert",
        },
        content_type="multipart/form-data",
    )
    assert new_work_without_periods_resp.status_code == 200, new_work_without_periods_resp.get_data(as_text=True)
    new_work_without_periods = new_work_without_periods_resp.get_json()["data"]
    rejected_row, = new_work_without_periods["rows"]
    assert new_work_without_periods["can_confirm"] is False and rejected_row["result"] == "rejected"
    assert [err["field"] for err in rejected_row["errors"]] == ["shift_start"]


def test_operator_calendar_identity_binding_readonly_formula_and_xlsx_crlf_roundtrip(client, monkeypatch):
    import openpyxl.xml

    insert_operator = ("INSERT INTO Operators(operator_id,name,created_at,updated_at) "
                       "VALUES ('OP-REF','王五','2026-01-01 08:00:00','2026-01-01 08:00:00')")
    with database(client) as conn:
        conn.execute(insert_operator)
        conn.commit()

    preview_bytes = file_bytes(
        [("OP-REF", DAY, "工作日", "08:00", "16:00", "多行\r\n备注")],
        headers=("工号", "日期", "类型", "班次开始", "班次结束", "备注"),
    )
    prev_resp = client.post(
        BASE + "/operator_calendar/preview",
        data={"file": (BytesIO(preview_bytes), "operator_calendar.csv"), "format": "csv", "mode": "upsert"},
        content_type="multipart/form-data",
    )
    assert prev_resp.status_code == 200, prev_resp.get_data(as_text=True)
    prev_data = prev_resp.get_json()["data"]
    assert prev_data["can_confirm"] is True

    # 删除后按同编号同字段重建人员（永久 ref 改变、Operators 行逐字段相同），旧预检确认必须 stale_write
    with database(client) as conn:
        conn.execute("DELETE FROM Operators WHERE operator_id='OP-REF'")
        conn.execute(insert_operator)
        conn.commit()
    stale = client.post(
        BASE + "/operator_calendar/confirm",
        json={
            "request_key": "op-ref-stale-00001",
            "write_token": prev_data["write_context"]["write_token"],
            "input": {"preview_ref": prev_data["preview_ref"]},
        },
    )
    assert stale.status_code == 409 and stale.get_json()["error"]["code"] == "stale_write"
    with database(client) as conn:
        assert not conn.execute("SELECT 1 FROM OperatorCalendar WHERE operator_id='OP-REF'").fetchall()

    # 只读参考列填 Excel 公式（=1+1）时，预检跳过只读列的公式报错并正常通过
    xlsx_with_readonly_formula = file_bytes(
        [("OP-REF", "=1+1", DAY, "工作日", "08:00", "16:00", "=1+1", "多行\r\n备注")],
        fmt="xlsx",
        headers=("工号", "人员姓名（只读）", "日期", "类型", "班次开始", "班次结束", "可排工时（小时）（只读）", "备注"),
    )
    formula_prev_resp = client.post(
        BASE + "/operator_calendar/preview",
        data={"file": (BytesIO(xlsx_with_readonly_formula), "operator_calendar.xlsx"), "format": "xlsx", "mode": "upsert"},
        content_type="multipart/form-data",
    )
    assert formula_prev_resp.status_code == 200, formula_prev_resp.get_data(as_text=True)
    formula_prev = formula_prev_resp.get_json()["data"]
    assert formula_prev["can_confirm"] is True
    assert formula_prev["rows"][0]["errors"] == []
    confirmed_formula = client.post(
        BASE + "/operator_calendar/confirm",
        json={
            "request_key": "op-ref-formula-00002",
            "write_token": formula_prev["write_context"]["write_token"],
            "input": {"preview_ref": formula_prev["preview_ref"]},
        },
    )
    assert confirmed_formula.status_code == 200, confirmed_formula.get_data(as_text=True)

    # LXML=False 下含 \r\n 备注的日历 XLSX 导出再回导保持 unchanged
    with database(client) as conn:
        conn.execute(
            "UPDATE OperatorCalendar SET remark=? WHERE operator_id='OP-REF' AND date=?",
            ("多行\r\n备注", DAY),
        )
        conn.commit()
    monkeypatch.setattr(openpyxl.xml, "LXML", False)
    export_prev = client.post(
        BASE + "/operator_calendar/export-preview",
        json={"range": {"start_date": DAY, "end_date": DAY}},
    )
    assert export_prev.status_code == 200, export_prev.get_data(as_text=True)
    exported_xlsx = client.get(
        BASE + "/operator_calendar/export",
        query_string={"export_ref": export_prev.get_json()["data"]["export_ref"], "format": "xlsx"},
    )
    assert exported_xlsx.status_code == 200, exported_xlsx.get_data(as_text=True)
    roundtrip_resp = client.post(
        BASE + "/operator_calendar/preview",
        data={"file": (BytesIO(exported_xlsx.data), "operator_calendar.xlsx"), "format": "xlsx", "mode": "upsert"},
        content_type="multipart/form-data",
    )
    assert roundtrip_resp.status_code == 200, roundtrip_resp.get_data(as_text=True)
    roundtrip_data = roundtrip_resp.get_json()["data"]
    assert roundtrip_data["can_confirm"] is True
    target_row, = roundtrip_data["rows"]
    assert target_row["result"] == "unchanged" and target_row["changes"] == {}
    assert target_row["after"]["remark"] == "多行\r\n备注"

    # D11: export-preview 传非法假值 snapshot_ref 时直接 400 拒绝，不静默降级为无令牌
    bad_snapshot = client.post(
        BASE + "/operator_calendar/export-preview",
        json={"range": {"start_date": DAY, "end_date": DAY}, "snapshot_ref": ""},
    )
    assert bad_snapshot.status_code == 400 and bad_snapshot.get_json()["error"]["code"] == "invalid_input"

    # D08: 预检时被工号不存在挡住的超长日期跨度，确认时人员已补建后触发 ValidationError(422) 而非 stale_write(409)
    span_bytes = file_bytes(
        [("OP-REF", "2020-01-01", "工作日", "08:00", "16:00"), ("OP-LATE", "2026-10-01", "工作日", "08:00", "16:00")],
        headers=("工号", "日期", "类型", "班次开始", "班次结束"),
    )
    span_prev = client.post(
        BASE + "/operator_calendar/preview",
        data={"file": (BytesIO(span_bytes), "operator_calendar.csv"), "format": "csv", "mode": "upsert"},
        content_type="multipart/form-data",
    ).get_json()["data"]
    with database(client) as conn:
        conn.execute("INSERT INTO Operators(operator_id,name,created_at,updated_at) VALUES ('OP-LATE','赵六','2026-01-01 08:00:00','2026-01-01 08:00:00')")
        conn.commit()
    span_confirm = client.post(
        BASE + "/operator_calendar/confirm",
        json={
            "request_key": "op-span-validation-00003",
            "write_token": span_prev["write_context"]["write_token"],
            "input": {"preview_ref": span_prev["preview_ref"]},
        },
    )
    assert span_confirm.status_code == 422 and span_confirm.get_json()["error"]["code"] == "invalid_input"

    # SRC-23: 导出绑定保存 row_count，下载在选中人员解析与快照核验后立即检查 XLSX 容量，早于 _public 投影；来源变化时超限下载优先返回 snapshot_stale
    from core.services.workbench.facts import file_writer
    from core.services.workbench.resource.calendar_files.operator_files import WorkbenchOperatorCalendarFileService

    op_ref = client.get("/api/workbench/v1/entities/operator", query_string={"query": "OP-REF"}).get_json()["data"]["entities"][0]["ref"]
    scoped_prev = client.post(
        BASE + "/operator_calendar/export-preview",
        json={"range": {"start_date": DAY, "end_date": DAY}, "scope": {"operator_refs": [op_ref]}},
    )
    assert scoped_prev.status_code == 200 and scoped_prev.get_json()["data"]["row_count"] == 1
    scoped_export_ref = scoped_prev.get_json()["data"]["export_ref"]

    monkeypatch.setattr(file_writer, "XLSX_MAX_ROWS", 2)
    boundary_xlsx = client.get(
        BASE + "/operator_calendar/export",
        query_string={"export_ref": scoped_export_ref, "format": "xlsx"},
    )
    assert boundary_xlsx.status_code == 200

    public_calls, orig_public = [], WorkbenchOperatorCalendarFileService._public

    def tracked_public(self, *args, **kwargs):
        public_calls.append(True)
        return orig_public(self, *args, **kwargs)

    monkeypatch.setattr(WorkbenchOperatorCalendarFileService, "_public", tracked_public)
    monkeypatch.setattr(file_writer, "XLSX_MAX_ROWS", 1)
    over_xlsx = client.get(
        BASE + "/operator_calendar/export",
        query_string={"export_ref": scoped_export_ref, "format": "xlsx"},
    )
    assert over_xlsx.status_code == 422 and over_xlsx.get_json()["error"]["code"] == "invalid_input"
    assert public_calls == []

    csv_ok = client.get(
        BASE + "/operator_calendar/export",
        query_string={"export_ref": scoped_export_ref, "format": "csv"},
    )
    assert csv_ok.status_code == 200 and len(public_calls) == 1

    public_calls.clear()
    with database(client) as conn:
        conn.execute("UPDATE OperatorCalendar SET efficiency=0.5 WHERE operator_id='OP-REF' AND date=?", (DAY,))
        conn.commit()
    stale_xlsx = client.get(
        BASE + "/operator_calendar/export",
        query_string={"export_ref": scoped_export_ref, "format": "xlsx"},
    )
    assert stale_xlsx.status_code == 409 and stale_xlsx.get_json()["error"]["code"] == "snapshot_stale"
    assert public_calls == []


def test_operator_calendar_import_batch_reuses_normalized_periods_without_json_redecode(client, monkeypatch):
    from core.models import calendar_periods

    with database(client) as conn:
        conn.executemany(
            "INSERT INTO Operators(operator_id,name) VALUES (?,?)",
            [("OP-B1", "甲"), ("OP-B2", "乙")],
        )
        conn.commit()

    decoded = []
    real_decode = calendar_periods.decode_periods_with_bounds

    def counted_decode(raw):
        decoded.append(raw)
        return real_decode(raw)

    monkeypatch.setattr(calendar_periods, "decode_periods_with_bounds", counted_decode)

    shared_json = calendar_periods.encode_periods([{"start": "08:00", "end": "16:00", "day_offset": 0}])
    batch_bytes = file_bytes(
        [
            ("OP-B1", DAY, "工作日", "08:00", "16:00"),
            ("OP-B1", OTHER, "工作日", "08:00", "16:00"),
            ("OP-B2", DAY, "工作日", "08:00", "16:00"),
        ],
        headers=("工号", "日期", "类型", "班次开始", "班次结束"),
    )
    resp = client.post(
        BASE + "/operator_calendar/preview",
        data={"file": (BytesIO(batch_bytes), "operator_calendar.csv"), "format": "csv", "mode": "upsert"},
        content_type="multipart/form-data",
    )
    assert resp.status_code == 200, resp.get_data(as_text=True)
    data = resp.get_json()["data"]
    assert data["can_confirm"] is True
    assert [row["result"] for row in data["rows"]] == ["new", "new", "new"]
    assert all(
        row["after"]["period_count"] == "1"
        and row["after"]["shift_start"] == "08:00"
        and row["after"]["shift_end"] == "16:00"
        for row in data["rows"]
    )
    assert decoded.count(shared_json) == 0

    decoded.clear()
    global_data = preview_ok(
        client,
        [
            (DAY, "工作日", "08:00", "16:00", "", "", "", ""),
            (OTHER, "工作日", "08:00", "16:00", "", "", "", ""),
            ("2026-10-03", "工作日", "08:00", "16:00", "", "", "", ""),
        ],
    )
    assert global_data["can_confirm"] is True
    assert [row["result"] for row in global_data["rows"]] == ["new", "new", "new"]
    assert all(
        row["after"]["period_count"] == "1"
        and row["after"]["shift_start"] == "08:00"
        and row["after"]["shift_end"] == "16:00"
        for row in global_data["rows"]
    )
    assert decoded.count(shared_json) == 0

    spaced_json = '[{"start": "08:00", "end": "16:00", "day_offset": 0}]'
    with database(client) as conn:
        conn.execute(
            "INSERT INTO WorkCalendar(date,day_type,efficiency,allow_normal,allow_urgent,remark,periods_json) "
            "VALUES (?,'workday',1,'yes','yes','初值',?)",
            (DAY, spaced_json),
        )
        conn.execute(
            "INSERT INTO OperatorCalendar(operator_id,date,day_type,efficiency,allow_normal,allow_urgent,remark,periods_json) "
            "VALUES ('OP-B1',?,'workday',1,'yes','yes','初值',?)",
            (DAY, spaced_json),
        )
        conn.commit()

    decoded.clear()
    kept_global = preview_ok(client, [(DAY, "", "", "", "", "", "", "仅改全局备注")])
    assert kept_global["can_confirm"] is True and kept_global["rows"][0]["result"] == "update"
    assert len(decoded) == 1 and decoded[0] == spaced_json

    decoded.clear()
    op_kept_resp = client.post(
        BASE + "/operator_calendar/preview",
        data={
            "file": (
                BytesIO(file_bytes([("OP-B1", DAY, "仅改个人备注")], headers=("工号", "日期", "备注"))),
                "operator_calendar.csv",
            ),
            "format": "csv",
            "mode": "upsert",
        },
        content_type="multipart/form-data",
    )
    assert op_kept_resp.status_code == 200
    assert op_kept_resp.get_json()["data"]["rows"][0]["result"] == "update"
    assert len(decoded) == 1 and decoded[0] == spaced_json


def test_overlong_period_count_strings_return_row_errors_instead_of_500(client):
    expected_error = [("period_count", "分段时间须同时填写工作时段数（0 至 8）；0 表示没有工作时段。")]
    preview = preview_ok(
        client,
        [
            (DAY, "工作日", "08:00", "16:00", "", "是", "是", "", "9" * 5000),
            (OTHER, "工作日", "08:00", "16:00", "", "是", "是", "", "0" * 5000 + "9"),
        ],
        headers=HEADERS + ("工作时段数",),
    )
    assert preview["can_confirm"] is False
    assert [row["result"] for row in preview["rows"]] == ["rejected", "rejected"]
    for row in preview["rows"]:
        assert [(err["field"], err["message"]) for err in row["errors"]] == expected_error

    with database(client) as conn:
        conn.execute("INSERT INTO Operators(operator_id,name) VALUES ('OP-LONG','丙')")
        conn.commit()
    op_bytes = file_bytes(
        [
            ("OP-LONG", DAY, "工作日", "08:00", "16:00", "9" * 5000),
            ("OP-LONG", OTHER, "工作日", "08:00", "16:00", "0" * 5000 + "9"),
        ],
        headers=("工号", "日期", "类型", "班次开始", "班次结束", "工作时段数"),
    )
    op_resp = client.post(
        BASE + "/operator_calendar/preview",
        data={"file": (BytesIO(op_bytes), "operator_calendar.csv"), "format": "csv", "mode": "upsert"},
        content_type="multipart/form-data",
    )
    assert op_resp.status_code == 200, op_resp.get_data(as_text=True)
    op_preview = op_resp.get_json()["data"]
    assert op_preview["can_confirm"] is False
    assert [row["result"] for row in op_preview["rows"]] == ["rejected", "rejected"]
    for row in op_preview["rows"]:
        assert [(err["field"], err["message"]) for err in row["errors"]] == expected_error


def test_operator_calendar_file_preserves_internal_whitespace_without_touching_sibling(client):
    from core.infrastructure.transaction import TransactionManager
    from core.services.common.excel_validators import _normalize_batch_date_cell, parse_spreadsheet_date_cell
    from core.services.workbench.resource.queries import WorkbenchResourceQueryService

    with database(client) as conn:
        op_reader = WorkbenchResourceQueryService(conn, "operator")
        for op_code, op_name in (("CAL-O", "无空格人员"), ("CAL O", "内部空格人员")):
            norm = op_reader.domain.normalize_input(
                "create", {"business_code": op_code, "label": op_name, "fields": {"status": "active"}}
            )
            with TransactionManager(conn).transaction():
                prep = op_reader.preparation_for("create", norm)
                change = op_reader.domain.prepare("create", norm, None, prep)
                op_reader.domain.apply_prepared(change)
        conn.commit()

    seed_bytes = file_bytes(
        [
            ("CAL-O", DAY, "工作日", "08:00", "16:00", "无空格原备注"),
            ("CAL O", DAY, "工作日", "08:00", "16:00", "内部空格原备注"),
        ],
        headers=("工号", "日期", "类型", "班次开始", "班次结束", "备注"),
    )
    seed_prev = client.post(
        BASE + "/operator_calendar/preview",
        data={"file": (BytesIO(seed_bytes), "operator_calendar.csv"), "format": "csv", "mode": "upsert"},
        content_type="multipart/form-data",
    ).get_json()["data"]
    assert seed_prev["can_confirm"] is True
    seed_confirm = client.post(
        BASE + "/operator_calendar/confirm",
        json={
            "request_key": "cal-whitespace-seed-00001",
            "write_token": seed_prev["write_context"]["write_token"],
            "input": {"preview_ref": seed_prev["preview_ref"]},
        },
    )
    assert seed_confirm.status_code == 200, seed_confirm.get_data(as_text=True)

    export_prev = client.post(
        BASE + "/operator_calendar/export-preview",
        json={"range": {"start_date": DAY, "end_date": DAY}},
    )
    assert export_prev.status_code == 200, export_prev.get_data(as_text=True)
    export_ref = export_prev.get_json()["data"]["export_ref"]
    for fmt in ("csv", "xlsx"):
        exported = client.get(
            BASE + "/operator_calendar/export",
            query_string={"export_ref": export_ref, "format": fmt},
        )
        assert exported.status_code == 200, exported.get_data(as_text=True)
        roundtrip_resp = client.post(
            BASE + "/operator_calendar/preview",
            data={"file": (BytesIO(exported.data), "operator_calendar." + fmt), "format": fmt, "mode": "upsert"},
            content_type="multipart/form-data",
        )
        assert roundtrip_resp.status_code == 200, roundtrip_resp.get_data(as_text=True)
        roundtrip = roundtrip_resp.get_json()["data"]
        assert roundtrip["can_confirm"] is True
        assert [row["result"] for row in roundtrip["rows"]] == ["unchanged", "unchanged"]
        assert {row["after"]["operator_code"] for row in roundtrip["rows"]} == {"CAL-O", "CAL O"}

    update_bytes = file_bytes(
        [("CAL O", DAY, "内部空格已更新备注")],
        headers=("工号", "日期", "备注"),
    )
    update_resp = client.post(
        BASE + "/operator_calendar/preview",
        data={"file": (BytesIO(update_bytes), "operator_calendar.csv"), "format": "csv", "mode": "upsert"},
        content_type="multipart/form-data",
    )
    assert update_resp.status_code == 200, update_resp.get_data(as_text=True)
    update_prev = update_resp.get_json()["data"]
    assert update_prev["can_confirm"] is True
    update_row, = update_prev["rows"]
    assert update_row["result"] == "update"
    assert update_row["business_code"] == "CAL O / " + DAY
    assert update_row["changes"] == {"remark": {"before": "内部空格原备注", "after": "内部空格已更新备注"}}

    confirmed = client.post(
        BASE + "/operator_calendar/confirm",
        json={
            "request_key": "cal-whitespace-update-00001",
            "write_token": update_prev["write_context"]["write_token"],
            "input": {"preview_ref": update_prev["preview_ref"]},
        },
    )
    assert confirmed.status_code == 200, confirmed.get_data(as_text=True)
    assert confirmed.get_json()["result"] == "committed"
    with database(client) as conn:
        rows = {
            r["operator_id"]: r["remark"]
            for r in conn.execute(
                "SELECT operator_id, remark FROM OperatorCalendar WHERE date=? AND operator_id IN ('CAL-O', 'CAL O')",
                (DAY,),
            )
        }
    assert rows == {"CAL-O": "无空格原备注", "CAL O": "内部空格已更新备注"}

    missing_bytes = file_bytes(
        [
            (" CAL-MISS ", DAY, "工作日", "08:00", "16:00"),
            ("\u3000CAL-MISS\u3000", DAY, "工作日", "08:00", "16:00"),
            ("CAL-MISS", DAY, "工作日", "08:00", "16:00"),
            ("CAL-O", "２０２６-１０-０１", "工作日", "08:00", "16:00"),
        ],
        headers=("工号", "日期", "类型", "班次开始", "班次结束"),
    )
    missing_resp = client.post(
        BASE + "/operator_calendar/preview",
        data={"file": (BytesIO(missing_bytes), "operator_calendar.csv"), "format": "csv", "mode": "upsert"},
        content_type="multipart/form-data",
    )
    assert missing_resp.status_code == 200, missing_resp.get_data(as_text=True)
    missing_prev = missing_resp.get_json()["data"]
    assert missing_prev["can_confirm"] is False
    assert [(r["errors"][0]["field"], r["errors"][0]["message"]) for r in missing_prev["rows"]] == [
        ("operator_code", "工号不能有首尾空格，请修正后重新导入。"),
        ("operator_code", "工号不能有首尾空格，请修正后重新导入。"),
        ("operator_code", "系统里找不到这个工号，这一行没有导入。请先在人员资料里维护好再导入。"),
        ("date", "日期必须填成 2026-10-01 或 2026/10/1 这样的年月日。"),
    ]
    from datetime import date

    assert parse_spreadsheet_date_cell("２０２６-１０-０１") == (None, "bad_format")
    assert parse_spreadsheet_date_cell("2026/9-9") == (date(2026, 9, 9), None)
    assert _normalize_batch_date_cell("２０２６-１０-０１", "交期")[0] is None


def test_single_day_calendar_saves_avoid_default_engine_and_context_reuses_encoded_defaults(client, monkeypatch):
    """OD-22：个人单日显式时段保存不触碰 _base_engine；全局单日保存通过公开 snapshot + apply_checked 复用同一 projection
    （仅建 1 次引擎、读 1 次默认时段）；CalendarNormalizationContext 直接复用已编码默认时段 JSON。"""
    from core.infrastructure.transaction import TransactionManager
    from core.services.scheduler.calendar import admin as calendar_admin_mod
    from core.services.scheduler.calendar.engine import CalendarEngine
    from core.services.workbench.resource.calendars import WorkbenchCalendarService
    from core.services.workbench.resource.operator_calendars import WorkbenchOperatorCalendarService

    with database(client) as conn:
        conn.execute("INSERT INTO Operators(operator_id,name) VALUES ('OP-NODFT','无默认')")
        conn.commit()
        op_service = WorkbenchOperatorCalendarService(conn, "OP-NODFT")

        def fail_base_engine(_self):
            raise AssertionError("显式时段个人单日保存不应初始化 _base_engine 或读取 WorkbenchCalendarDefaults")

        monkeypatch.setattr(WorkbenchOperatorCalendarService, "_base_engine", fail_base_engine)
        monkeypatch.setattr(
            CalendarEngine,
            "register_period_facts",
            lambda *_a, **_kw: (_ for _ in ()).throw(AssertionError("单日保存不应向引擎缓存写入无读者的 PeriodFacts")),
        )
        op_engines = 0
        orig_engine_init = CalendarEngine.__init__

        def fail_op_engine(engine_self, *args, **kwargs):
            nonlocal op_engines
            op_engines += 1
            return orig_engine_init(engine_self, *args, **kwargs)

        monkeypatch.setattr(CalendarEngine, "__init__", fail_op_engine)

        with TransactionManager(conn).transaction(begin_immediate=True):
            op_before = op_service.day_state(DAY, op_service.range_states(DAY, DAY))
            op_payload = WorkbenchOperatorCalendarService.normalize(
                "upsert",
                {
                    "date": DAY,
                    "fields": {
                        "type": "work",
                        "periods": [{"start": "08:00", "end": "16:00", "day_offset": 0}],
                        "eff": 100,
                        "allowNormal": "yes",
                        "allowUrgent": "yes",
                        "note": "显式个人",
                    },
                },
            )
            op_out = op_service.apply_checked("upsert", op_payload, op_before)
            assert op_out.result == "committed"

            # 沿用既有个人行时段只改备注，同样不触碰 _base_engine
            op_before_update = op_service.day_state(DAY, op_service.range_states(DAY, DAY))
            op_note_payload = WorkbenchOperatorCalendarService.normalize(
                "upsert",
                {
                    "date": DAY,
                    "fields": {
                        "type": "work",
                        "eff": 100,
                        "allowNormal": "yes",
                        "allowUrgent": "yes",
                        "note": "仅改个人备注",
                    },
                },
            )
            op_note_out = op_service.apply_checked("upsert", op_note_payload, op_before_update)
            assert op_note_out.result == "committed"
            assert op_engines == 0

            # 存量个人行 periods_json 损坏时，沿用旧时段保存仍经 decode_period_facts 报存储损坏 500
            from core.models.content import StoredJsonCorrupt

            conn.execute("UPDATE OperatorCalendar SET periods_json='broken' WHERE operator_id='OP-NODFT' AND date=?", (DAY,))
            op_corrupt_before = op_service.day_state(DAY, op_service.range_states(DAY, DAY))
            with pytest.raises(StoredJsonCorrupt):
                op_service.apply_checked("upsert", op_note_payload, op_corrupt_before)
            conn.execute(
                "UPDATE OperatorCalendar SET periods_json='[{\"start\":\"08:00\",\"end\":\"16:00\",\"day_offset\":0}]' "
                "WHERE operator_id='OP-NODFT' AND date=?",
                (DAY,),
            )

    # 全局单日保存通过公开 snapshot + apply_checked：只构建 1 次 CalendarEngine，只读 1 次默认时段，不新建第二份引擎。
    monkeypatch.undo()
    with database(client) as conn:
        global_service = WorkbenchCalendarService(conn)
        engines_created = 0
        orig_init = CalendarEngine.__init__

        def count_engine(engine_self, *args, **kwargs):
            nonlocal engines_created
            engines_created += 1
            return orig_init(engine_self, *args, **kwargs)

        monkeypatch.setattr(CalendarEngine, "__init__", count_engine)
        statements = []
        conn.set_trace_callback(statements.append)
        try:
            with TransactionManager(conn).transaction(begin_immediate=True):
                checked = global_service.snapshot(DAY)
                monkeypatch.setattr(
                    CalendarEngine,
                    "register_period_facts",
                    lambda *_a, **_kw: (_ for _ in ()).throw(
                        AssertionError("全局单日保存不应向引擎缓存写入无读者的 PeriodFacts")
                    ),
                )
                g_payload = WorkbenchCalendarService.normalize(
                    "upsert",
                    {
                        "date": DAY,
                        "fields": {
                            "type": "work",
                            "periods": [{"start": "08:00", "end": "16:00", "day_offset": 0}],
                            "eff": 100,
                            "allowNormal": "yes",
                            "allowUrgent": "yes",
                            "note": "显式全局",
                        },
                    },
                )
                g_out = global_service.apply_checked("upsert", g_payload, checked)
                assert g_out.result == "committed"
        finally:
            conn.set_trace_callback(None)
        assert engines_created == 1
        default_reads = [sql for sql in statements if "WorkbenchCalendarDefaults" in sql and "SELECT" in sql.upper()]
        assert len(default_reads) == 1

    # 验证 WorkCalendarNormalizationContext 复用引擎 default_period_entry().periods_json，不再调用 admin.encode_periods 二次编码。
    monkeypatch.undo()
    with database(client) as conn:
        global_service = WorkbenchCalendarService(conn)
        expected_json = global_service._base_engine().default_period_entry().periods_json
        monkeypatch.setattr(
            calendar_admin_mod,
            "encode_periods",
            lambda *_a, **_kw: (_ for _ in ()).throw(AssertionError("不应重复编码已校验的默认时段 JSON")),
        )
        assert global_service._normalization_context().workday_periods_json() == expected_json


def test_calendar_xlsx_rejects_hidden_date_in_shift_columns_and_preserves_remark_text(client):
    """MINOR-2：全局与个人日历 XLSX 班次列拒绝隐藏日期（含 2026-10-01 08:00、1.0 与原生 <c t="d">），
    纯 08:00 / 00:00 放行，且备注列带时刻格式日期仍按 str(time) 保真转文本。"""
    from datetime import datetime, time
    from zipfile import ZIP_DEFLATED, ZipFile

    import openpyxl

    with database(client) as conn:
        conn.execute("INSERT INTO Operators(operator_id,name) VALUES ('OP-HD','测试员')")
        conn.commit()

    def _build_xlsx(headers, data_rows, formats_by_row, *, iso_patch=None):
        book = openpyxl.Workbook()
        sheet = book.worksheets[0]
        sheet.append(list(headers))
        for row_idx, values in enumerate(data_rows, 2):
            sheet.append(list(values))
            for col_idx, fmt in formats_by_row.get(row_idx, {}).items():
                sheet.cell(row_idx, col_idx).number_format = fmt
        buf = BytesIO()
        book.save(buf)
        book.close()
        if iso_patch is None:
            return buf.getvalue()
        cell_ref, iso_literal = iso_patch
        patched = BytesIO()
        with ZipFile(BytesIO(buf.getvalue()), "r") as zin, ZipFile(patched, "w", ZIP_DEFLATED) as zout:
            for item in zin.infolist():
                data = zin.read(item.filename)
                if item.filename == "xl/worksheets/sheet1.xml":
                    xml = data.decode("utf-8")
                    marker = f'<c r="{cell_ref}"'
                    start = xml.index(marker)
                    end = xml.index("</c>", start) + 4
                    open_tag = xml[start : xml.index(">", start)]
                    s_attr = next(part for part in open_tag.split() if part.startswith('s="'))
                    xml = xml[:start] + f'<c r="{cell_ref}" {s_attr} t="d"><v>{iso_literal}</v></c>' + xml[end:]
                    data = xml.encode("utf-8")
                zout.writestr(item, data)
        return patched.getvalue()

    # 1. 全局工作日历：3 行隐藏日期均在班次列被拒，第 4 行纯时刻 + 备注含带时刻格式日期正常通过
    global_xlsx = _build_xlsx(
        HEADERS,
        [
            (DAY, "工作日", datetime(2026, 10, 1, 8, 0), "16:00", "", "", "", ""),
            (OTHER, "工作日", "08:00", 1.0, "", "", "", ""),
            ("2026-10-03", "工作日", time(8, 0), "16:00", "", "", "", ""),
            ("2026-10-04", "工作日", time(8, 0), 0.0, "", "", "", datetime(2026, 10, 4, 12, 0)),
        ],
        {
            2: {3: "h:mm"},
            3: {4: "h:mm"},
            4: {3: "h:mm"},
            5: {3: "h:mm", 4: "h:mm", 8: "h:mm"},
        },
        iso_patch=("C4", "2026-10-03T08:00:00"),
    )
    g_resp = client.post(
        BASE + "/work_calendar/preview",
        data={"file": (BytesIO(global_xlsx), "global.xlsx"), "format": "xlsx", "mode": "upsert"},
        content_type="multipart/form-data",
    )
    assert g_resp.status_code == 200, g_resp.get_data(as_text=True)
    g_rows = g_resp.get_json()["data"]["rows"]
    assert [row["result"] for row in g_rows] == ["rejected", "rejected", "rejected", "new"]
    assert any(err["field"] == "shift_start" and "带了日期" in err["message"] for err in g_rows[0]["errors"])
    assert any(err["field"] == "shift_end" and "带了日期" in err["message"] for err in g_rows[1]["errors"])
    assert any(err["field"] == "shift_start" and "带了日期" in err["message"] for err in g_rows[2]["errors"])
    assert g_rows[3]["after"]["shift_start"] == "08:00" and g_rows[3]["after"]["shift_end"] == "00:00"
    assert g_rows[3]["after"]["remark"] == "12:00:00"

    # 2. 个人日历：同样在班次列拒绝隐藏日期，纯时刻与备注保真放行
    op_headers = ("工号", "日期", "类型", "班次开始", "班次结束", "备注")
    op_xlsx = _build_xlsx(
        op_headers,
        [
            ("OP-HD", DAY, "工作日", datetime(2026, 10, 1, 8, 0), "16:00", ""),
            ("OP-HD", OTHER, "工作日", "08:00", 1.0, ""),
            ("OP-HD", "2026-10-03", "工作日", time(8, 0), "16:00", ""),
            ("OP-HD", "2026-10-04", "工作日", time(8, 0), 0.0, datetime(2026, 10, 4, 12, 0)),
        ],
        {
            2: {4: "h:mm"},
            3: {5: "h:mm"},
            4: {4: "h:mm"},
            5: {4: "h:mm", 5: "h:mm", 6: "h:mm"},
        },
        iso_patch=("D4", "2026-10-03T08:00:00"),
    )
    op_resp = client.post(
        BASE + "/operator_calendar/preview",
        data={"file": (BytesIO(op_xlsx), "op.xlsx"), "format": "xlsx", "mode": "upsert"},
        content_type="multipart/form-data",
    )
    assert op_resp.status_code == 200, op_resp.get_data(as_text=True)
    op_rows = op_resp.get_json()["data"]["rows"]
    assert [row["result"] for row in op_rows] == ["rejected", "rejected", "rejected", "new"]
    assert any(err["field"] == "shift_start" and "带了日期" in err["message"] for err in op_rows[0]["errors"])
    assert any(err["field"] == "shift_end" and "带了日期" in err["message"] for err in op_rows[1]["errors"])
    assert any(err["field"] == "shift_start" and "带了日期" in err["message"] for err in op_rows[2]["errors"])
    assert op_rows[3]["after"]["shift_start"] == "08:00" and op_rows[3]["after"]["shift_end"] == "00:00"
    assert op_rows[3]["after"]["remark"] == "12:00:00"


def test_calendar_xlsx_rejects_partial_clock_in_shift_columns_and_preserves_remark_text(client):
    """MINOR-5：全局与个人日历 XLSX 班次列拒绝隐藏小时或分钟的残缺时刻格式（如 mm:ss 下的 08:00），
    备注列套用 mm:ss 仍按 str(time) 保真转文本。"""
    from datetime import time

    import openpyxl

    with database(client) as conn:
        conn.execute("INSERT INTO Operators(operator_id,name) VALUES ('OP-PC','残缺时刻员')")
        conn.commit()

    def _build_xlsx(headers, data_rows, formats_by_row):
        book = openpyxl.Workbook()
        sheet = book.worksheets[0]
        sheet.append(list(headers))
        for row_idx, values in enumerate(data_rows, 2):
            sheet.append(list(values))
            for col_idx, fmt in formats_by_row.get(row_idx, {}).items():
                sheet.cell(row_idx, col_idx).number_format = fmt
        buf = BytesIO()
        book.save(buf)
        book.close()
        return buf.getvalue()

    # 1. 全局工作日历：第 2 行班次开始为 mm:ss 被拒，第 3 行正常班次 + 备注列 mm:ss 保真放行
    global_xlsx = _build_xlsx(
        HEADERS,
        [
            (DAY, "工作日", time(8, 0), "16:00", "", "", "", ""),
            (OTHER, "工作日", time(8, 0), time(16, 0), "", "", "", time(8, 0)),
        ],
        {
            2: {3: "mm:ss"},
            3: {3: "h:mm", 4: "h:mm", 8: "mm:ss"},
        },
    )
    g_resp = client.post(
        BASE + "/work_calendar/preview",
        data={"file": (BytesIO(global_xlsx), "global_partial_clock.xlsx"), "format": "xlsx", "mode": "upsert"},
        content_type="multipart/form-data",
    )
    assert g_resp.status_code == 200, g_resp.get_data(as_text=True)
    g_rows = g_resp.get_json()["data"]["rows"]
    assert [row["result"] for row in g_rows] == ["rejected", "new"]
    assert any(err["field"] == "shift_start" and "同时显示小时和分钟" in err["message"] for err in g_rows[0]["errors"])
    assert g_rows[1]["after"]["shift_start"] == "08:00" and g_rows[1]["after"]["shift_end"] == "16:00"
    assert g_rows[1]["after"]["remark"] == "08:00:00"

    # 2. 个人日历：同样在班次列拒绝 mm:ss，备注列保真转文本
    op_headers = ("工号", "日期", "类型", "班次开始", "班次结束", "备注")
    op_xlsx = _build_xlsx(
        op_headers,
        [
            ("OP-PC", DAY, "工作日", time(8, 0), "16:00", ""),
            ("OP-PC", OTHER, "工作日", time(8, 0), time(16, 0), time(8, 0)),
        ],
        {
            2: {4: "mm:ss"},
            3: {4: "h:mm", 5: "h:mm", 6: "mm:ss"},
        },
    )
    op_resp = client.post(
        BASE + "/operator_calendar/preview",
        data={"file": (BytesIO(op_xlsx), "op_partial_clock.xlsx"), "format": "xlsx", "mode": "upsert"},
        content_type="multipart/form-data",
    )
    assert op_resp.status_code == 200, op_resp.get_data(as_text=True)
    op_rows = op_resp.get_json()["data"]["rows"]
    assert [row["result"] for row in op_rows] == ["rejected", "new"]
    assert any(err["field"] == "shift_start" and "同时显示小时和分钟" in err["message"] for err in op_rows[0]["errors"])
    assert op_rows[1]["after"]["shift_start"] == "08:00" and op_rows[1]["after"]["shift_end"] == "16:00"
    assert op_rows[1]["after"]["remark"] == "08:00:00"


def test_calendar_import_preview_is_unbound_and_exports_bind_narrow_source_revisions(client):
    """OD16：日历导入预览统一返 unbound_snapshot（snapshot_ref=None）；日历导出只绑实际读取的源修订键。"""
    # 1. 导入预览返回 snapshot_ref=None（与其余导入家族一致）。
    content = file_bytes([(DAY, "工作日", "08:00", "16:00", "100", "是", "是", "")], "csv")
    prev_resp = client.post(
        BASE + "/work_calendar/preview",
        data={"file": (BytesIO(content), "calendar.csv"), "format": "csv", "mode": "upsert"},
        content_type="multipart/form-data",
    )
    assert prev_resp.status_code == 200, prev_resp.get_data(as_text=True)
    assert prev_resp.get_json()["meta"]["snapshot_ref"] is None

    # 2. 全局日历导出只绑 ("work_calendar",)：改默认工作时段不使导出过期，改 WorkCalendar 才过期。
    g_exp = client.post(BASE + "/work_calendar/export-preview", json={"range": {"start_date": DAY, "end_date": DAY}})
    assert g_exp.status_code == 200
    g_ref = g_exp.get_json()["data"]["export_ref"]
    with database(client) as conn:
        conn.execute(
            "INSERT INTO WorkbenchCalendarDefaults(singleton,periods_json) "
            "VALUES (1,'[{\"start\":\"09:00\",\"end\":\"17:00\",\"day_offset\":0}]') "
            "ON CONFLICT(singleton) DO UPDATE SET periods_json=excluded.periods_json"
        )
        conn.commit()
    still_ok = client.get(BASE + "/work_calendar/export", query_string={"export_ref": g_ref, "format": "csv"})
    assert still_ok.status_code == 200, still_ok.get_data(as_text=True)
    with database(client) as conn:
        conn.execute(
            "INSERT INTO WorkCalendar(date,day_type,efficiency,allow_normal,allow_urgent,periods_json) "
            "VALUES (?,'holiday',1.0,'no','no','[]') "
            "ON CONFLICT(date) DO UPDATE SET day_type=excluded.day_type, efficiency=excluded.efficiency, "
            "allow_normal=excluded.allow_normal, allow_urgent=excluded.allow_urgent, periods_json=excluded.periods_json",
            (DAY,),
        )
        conn.commit()
    stale_global = client.get(BASE + "/work_calendar/export", query_string={"export_ref": g_ref, "format": "csv"})
    assert stale_global.status_code == 409 and stale_global.get_json()["error"]["code"] == "snapshot_stale"

    # 3. 个人日历导出只绑 ("operator_calendar", "operators")：改 WorkCalendar 不使其过期，改 Operators/OperatorCalendar 才过期。
    with database(client) as conn:
        conn.execute("INSERT INTO Operators(operator_id,name) VALUES ('OP-EXP','测试人')")
        conn.commit()
    op_exp = client.post(BASE + "/operator_calendar/export-preview", json={"range": {"start_date": DAY, "end_date": DAY}})
    assert op_exp.status_code == 200
    op_ref = op_exp.get_json()["data"]["export_ref"]
    with database(client) as conn:
        conn.execute("UPDATE WorkCalendar SET remark='无关全局改动' WHERE date=?", (DAY,))
        conn.commit()
    op_still_ok = client.get(BASE + "/operator_calendar/export", query_string={"export_ref": op_ref, "format": "csv"})
    assert op_still_ok.status_code == 200, op_still_ok.get_data(as_text=True)
    with database(client) as conn:
        conn.execute("UPDATE Operators SET name='改名触发过期' WHERE operator_id='OP-EXP'")
        conn.commit()
    op_stale = client.get(BASE + "/operator_calendar/export", query_string={"export_ref": op_ref, "format": "csv"})
    assert op_stale.status_code == 409 and op_stale.get_json()["error"]["code"] == "snapshot_stale"


def test_shared_export_refs_refuse_another_family_and_calendar_download_resolves_its_read_snapshot(client):
    """资源、关系、日历导出凭据共用一个登记作用域：拿一类的凭据去另一类下载口，先按种类返 409，不去读对方的字段。
    本类下载沿用预检的读票与时刻作响应头；日历凭据凭原读票解析到期，读票过期后下载返 409。"""
    api = "/api/workbench/v1"
    listed = client.get(api + "/entities/operator", query_string={"size": 200})
    assert listed.status_code == 200, listed.get_data(as_text=True)
    body = {"selection": "all", "scope": {}, "page_size": 200, "snapshot_ref": listed.get_json()["meta"]["snapshot_ref"]}
    calendar_body = {"range": {"start_date": DAY, "end_date": DAY}}
    previews = {
        api + "/exports/operator": client.post(api + "/exports/operator/preview", json=body),
        api + "/relation-files/operator_machine/export": client.post(
            api + "/relation-files/operator_machine/export-preview", json=body),
        BASE + "/work_calendar/export": client.post(BASE + "/work_calendar/export-preview", json=calendar_body),
        BASE + "/operator_calendar/export": client.post(BASE + "/operator_calendar/export-preview", json=calendar_body),
    }
    for owner, preview in previews.items():
        assert preview.status_code == 200, preview.get_data(as_text=True)
        approved = preview.get_json()
        for target in previews:
            response = client.get(target, query_string={"export_ref": approved["data"]["export_ref"], "format": "csv"})
            if target == owner:
                assert response.status_code == 200, response.get_data(as_text=True)
                assert (response.headers["X-Workbench-Snapshot-Ref"], response.headers["X-Workbench-As-Of"]) == (
                    approved["meta"]["snapshot_ref"], approved["meta"]["as_of"])
            else:
                assert response.status_code == 409, (owner, target, response.get_data(as_text=True))
                assert response.get_json()["error"]["message"] == "这次导出的编号属于另一类记录，没有开始下载。请刷新页面后重新点「导出」。"

    calendar = previews[BASE + "/work_calendar/export"].get_json()
    read_tokens = client.application.extensions["aps_public_opaque_tokens"]["workbench-read-v1"]["tokens"]
    read_tokens[calendar["meta"]["snapshot_ref"]]["expires_at"] = 0
    expired = client.get(BASE + "/work_calendar/export", query_string={"export_ref": calendar["data"]["export_ref"], "format": "csv"})
    assert expired.status_code == 409 and expired.get_json()["error"]["code"] == "snapshot_stale"


def test_operator_calendar_export_prioritizes_stale_409_over_deleted_404_and_global_import_formats_date_once(
    client, monkeypatch
):
    """R6-MIN-6 + R6-OD-14：带票预检与下载在所选人员被删后优先返 409 snapshot_stale，无票首读遇不存在人员返 404 且零孤儿读票；
    全局日历导入每个有效日期只调用 1 次 date.isoformat()。"""
    from datetime import date

    from core.services.workbench.resource.calendar_files import files as global_files_mod

    with database(client) as conn:
        conn.execute("INSERT INTO Operators(operator_id,name) VALUES ('OP-DEL-409','待删人员')")
        conn.commit()
        op_entity_ref = conn.execute(
            "SELECT ref FROM WorkbenchEntityRefs WHERE kind='operator' AND entity_key='OP-DEL-409' AND active=1"
        ).fetchone()[0]

    first_prev = client.post(
        BASE + "/operator_calendar/export-preview",
        json={"range": {"start_date": DAY, "end_date": DAY}, "scope": {"operator_refs": [op_entity_ref]}},
    )
    assert first_prev.status_code == 200, first_prev.get_data(as_text=True)
    first_json = first_prev.get_json()
    old_snap = first_json["meta"]["snapshot_ref"]
    old_export_ref = first_json["data"]["export_ref"]

    with database(client) as conn:
        conn.execute("DELETE FROM Operators WHERE operator_id='OP-DEL-409'")
        conn.commit()

    # 1) 带旧读票预检或带旧导出票下载（CSV / XLSX）：先核对读快照与容量，精确返回 409 snapshot_stale 而非 404。
    stale_prev = client.post(
        BASE + "/operator_calendar/export-preview",
        json={
            "range": {"start_date": DAY, "end_date": DAY},
            "scope": {"operator_refs": [op_entity_ref]},
            "snapshot_ref": old_snap,
        },
    )
    assert stale_prev.status_code == 409 and stale_prev.get_json()["error"]["code"] == "snapshot_stale"
    for fmt in ("csv", "xlsx"):
        stale_dl = client.get(
            BASE + "/operator_calendar/export",
            query_string={"export_ref": old_export_ref, "format": fmt},
        )
        assert stale_dl.status_code == 409 and stale_dl.get_json()["error"]["code"] == "snapshot_stale"

    # 2) 无票首读遇已删人员：返回 404 entity_not_found 且零签发孤儿读票。
    read_tokens = client.application.extensions["aps_public_opaque_tokens"]["workbench-read-v1"]["tokens"]
    before_tokens = set(read_tokens)
    unbound_404 = client.post(
        BASE + "/operator_calendar/export-preview",
        json={"range": {"start_date": DAY, "end_date": DAY}, "scope": {"operator_refs": [op_entity_ref]}},
    )
    assert unbound_404.status_code == 404 and unbound_404.get_json()["error"]["code"] == "entity_not_found"
    assert set(read_tokens) == before_tokens

    # 3) R6-OD-14：全局日历导入直接复用准入阶段已生成的 ISO 日期字符串，_load_states 不再对端点二次调 .isoformat()。
    iso_calls = []
    real_read_date = global_files_mod.read_date

    class _CountedIsoDate(date):
        def isoformat(self):
            text = super().isoformat()
            iso_calls.append(text)
            return text

    monkeypatch.setattr(
        global_files_mod,
        "read_date",
        lambda raw, key: (lambda d: _CountedIsoDate(d.year, d.month, d.day))(real_read_date(raw, key)),
    )
    g_csv = file_bytes(
        [
            ("2026-10-01", "工作日", "08:00", "16:00", "100", "是", "是", ""),
            ("2026-10-03", "假期", "", "", "", "否", "否", ""),
        ],
        "csv",
    )
    g_prev = client.post(
        BASE + "/work_calendar/preview",
        data={"file": (BytesIO(g_csv), "calendar.csv"), "format": "csv", "mode": "upsert"},
        content_type="multipart/form-data",
    )
    assert g_prev.status_code == 200 and g_prev.get_json()["data"]["can_confirm"] is True
    assert iso_calls == ["2026-10-01", "2026-10-03"]


def test_global_calendar_import_configured_note_update_ignores_unrelated_default_periods_change(client):
    """R2-m15：全局日历文件预览 row['expected'] 仅绑定原始日期事实（不含 effective/default_periods）：
    1) 已配置日期仅修改备注时，确认前无关默认工作时段变更不误报 409 stale_write；
    2) 未配置日期借用默认工作时段的新建行，确认前默认工作时段变更仍因 after/input 变化精准报 409 stale_write。"""
    seed = preview_ok(client, [(DAY, "工作日", "08:00", "16:00", "100", "是", "是", "原备注")])
    assert confirm(client, seed, key="cal-file-expected-seed-001").status_code == 200

    note_only_prev = preview_ok(client, [(DAY, "", "", "", "", "", "", "仅改备注")])
    assert note_only_prev["can_confirm"] is True and note_only_prev["rows"][0]["result"] == "update"

    with database(client) as conn:
        conn.execute(
            "INSERT INTO WorkbenchCalendarDefaults(singleton,periods_json) "
            "VALUES (1,'[{\"start\":\"09:00\",\"end\":\"17:00\",\"day_offset\":0}]') "
            "ON CONFLICT(singleton) DO UPDATE SET periods_json=excluded.periods_json, revision=revision+1"
        )
        conn.commit()

    ok_resp = confirm(client, note_only_prev, key="cal-file-expected-note-001")
    assert ok_resp.status_code == 200, ok_resp.get_data(as_text=True)
    assert ok_resp.get_json()["result"] == "committed"
    assert days(client)[DAY] == ("workday", 8.0)
    with database(client) as conn:
        assert conn.execute("SELECT remark FROM WorkCalendar WHERE date=?", (DAY,)).fetchone()["remark"] == "仅改备注"

    borrowing_prev = preview_ok(client, [(OTHER, "工作日", "", "", "", "", "", "借用默认时段")])
    assert borrowing_prev["can_confirm"] is True and borrowing_prev["rows"][0]["result"] == "new"

    with database(client) as conn:
        conn.execute(
            "UPDATE WorkbenchCalendarDefaults SET periods_json='[{\"start\":\"10:00\",\"end\":\"18:00\",\"day_offset\":0}]', "
            "revision=revision+1 WHERE singleton=1"
        )
        conn.commit()

    stale_resp = confirm(client, borrowing_prev, key="cal-file-expected-borrow-001")
    assert stale_resp.status_code == 409 and stale_resp.get_json()["error"]["code"] == "stale_write"
    assert OTHER not in days(client)


