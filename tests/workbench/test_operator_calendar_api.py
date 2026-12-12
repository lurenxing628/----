"""个人工作日历月视图签发能力，单日保存后清除实际记录；范围设置逐日展开、范围清除只删已有行；选人导出只在预检准入一次。"""

import sqlite3
from contextlib import closing

import pytest

from core.models.calendar_periods import decode_periods
from tests.workbench.calendar_api_support import assert_read_failure, deny_table_reads

BASE = "/api/workbench/v1/entities/operator/"
DAY = "2026-10-05"
WORK = {
    "type": "work",
    "periods": [{"start": "09:00", "end": "17:30", "day_offset": 0}],
    "eff": 90,
    "allowNormal": "yes",
    "allowUrgent": "no",
    "note": "早班",
}


@pytest.fixture(name="client")
def operator_calendar_client(db_env):
    from app import create_app

    app = create_app()
    rules = {rule.rule for rule in app.url_map.iter_rules()}
    assert BASE + "<ref>/calendar/month" in rules and BASE + "<ref>/calendar/range-confirm" in rules
    assert BASE + "<ref>/calendar/range-clear" not in rules
    client = app.test_client()
    with database(client) as conn:
        conn.execute("INSERT INTO OpTypes(op_type_id,name,category) VALUES ('OT1','车','internal')")
        conn.executemany("INSERT INTO Operators(operator_id,name,status) VALUES (?,?,'active')",
                         [("OP001", "张三"), ("OP002", "李四")])
        conn.commit()
    return client


def database(client):
    conn = sqlite3.connect(client.application.config["DATABASE_PATH"])
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")
    return closing(conn)


def ref_of(client, code):
    with database(client) as conn:
        row = conn.execute("SELECT ref FROM WorkbenchEntityRefs WHERE kind='operator' AND entity_key=? AND active=1",
                           (code,)).fetchone()
        assert row is not None, code
        return row["ref"]


def stored(client, code, day):
    with database(client) as conn:
        row = conn.execute("SELECT * FROM OperatorCalendar WHERE operator_id=? AND date=?", (code, day)).fetchone()
        return dict(row) if row else None


def month(client, ref, year=2026, number=10):
    response = client.get(BASE + ref + "/calendar/month", query_string={"year": year, "month": number})
    assert response.status_code == 200, response.get_data(as_text=True)
    return response.get_json()["data"]


def command(client, ref, action, payload, token, key="operator-calendar-request-00001"):
    return client.post(BASE + ref + "/calendar/" + action,
                       json={"request_key": key, "write_token": token, "input": payload})


SPAN = {"start_date": "2026-10-01", "end_date": "2026-10-07"}
CLEAR = {**SPAN, "scope": "all", "operation": "delete"}
SET_WORK = {"type": "work", "periods": [{"start": "08:00", "end": "16:00", "day_offset": 0}], "eff": 100,
            "allowNormal": "yes", "allowUrgent": "yes"}


def range_preview(client, ref, payload):
    response = client.post(BASE + ref + "/calendar/range-preview", json={"input": payload})
    assert response.status_code == 200, response.get_data(as_text=True)
    return response.get_json()["data"]


def range_confirm(client, ref, data, key="operator-calendar-range-00001", payload=None):
    """确认送的是预检回显的这次范围操作，凭预检签发的写令牌；``payload`` 只给要故意送别的输入时用。"""
    return command(client, ref, "range-confirm", data["range"] if payload is None else payload,
                   data["write_context"]["write_token"], key=key)


def save_day(client, ref, day, fields, key):
    saved = command(client, ref, "upsert", {"date": day, "fields": fields},
                    month(client, ref)["write_context"]["write_token"], key=key)
    assert saved.status_code == 200, saved.get_data(as_text=True)


def test_save_one_day_then_clear_it(client):
    ref = ref_of(client, "OP001")
    initial_resp = client.get(BASE + ref + "/calendar/month", query_string={"year": 2026, "month": 10}).get_json()
    token = initial_resp["data"]["write_context"]["write_token"]
    snapshot_ref = initial_resp["meta"]["snapshot_ref"]
    repeated = client.get(BASE + ref + "/calendar/month", query_string={"year": 2026, "month": 10, "snapshot_ref": snapshot_ref})
    assert repeated.status_code == 200
    saved = command(client, ref, "upsert", {"date": DAY, "fields": WORK}, token)
    assert saved.status_code == 200, saved.get_data(as_text=True)
    assert saved.get_json()["result"] == "committed"
    stale = client.get(BASE + ref + "/calendar/month", query_string={"year": 2026, "month": 10, "snapshot_ref": snapshot_ref})
    assert stale.status_code == 409 and stale.get_json()["error"]["code"] == "snapshot_stale"
    row = stored(client, "OP001", DAY)
    assert row is not None
    assert decode_periods(row["periods_json"]) == WORK["periods"]

    after = month(client, ref)
    configured = [day for day in after["days"] if day["explicit"]]
    assert len(configured) == 1 and configured[0]["date"] == DAY and configured[0]["periods"] == WORK["periods"]

    periods = [{"start": "08:00", "end": "12:00", "day_offset": 0},
               {"start": "13:00", "end": "17:00", "day_offset": 0}]
    split_saved = command(client, ref, "upsert",
                          {"date": DAY, "fields": {"type": "work", "periods": periods, "eff": 100}},
                          after["write_context"]["write_token"], key="operator-calendar-request-00002")
    assert split_saved.status_code == 200 and split_saved.get_json()["result"] == "committed"
    split_row = stored(client, "OP001", DAY)
    assert split_row is not None
    assert decode_periods(split_row["periods_json"]) == periods

    after_split = month(client, ref)
    rejected = command(client, ref, "upsert",
                       {"date": DAY, "fields": {"type": "work", "periods": None, "eff": 100}},
                       after_split["write_context"]["write_token"], key="operator-calendar-request-00003")
    assert rejected.status_code == 422 and rejected.get_json()["error"]["code"] == "invalid_input"

    cleared = command(client, ref, "delete", {"date": DAY}, after_split["write_context"]["write_token"],
                      key="operator-calendar-request-00004")
    assert cleared.status_code == 200 and cleared.get_json()["result"] == "committed"
    assert stored(client, "OP001", DAY) is None


@pytest.mark.parametrize("operator_code", ["OP:1", "OP%1"])
def test_new_day_receipt_uses_escaped_operator_identity(client, operator_code):
    from core.infrastructure.workbench_metadata_schema import entity_key

    day = "2026-10-15"
    with database(client) as conn:
        conn.execute("INSERT INTO Operators(operator_id,name,status) VALUES (?,?,'active')",
                     (operator_code, "特殊工号"))
        conn.commit()
    ref = ref_of(client, operator_code)
    token = month(client, ref)["write_context"]["write_token"]
    saved = command(client, ref, "upsert", {"date": day, "fields": WORK}, token)
    assert saved.status_code == 200, saved.get_data(as_text=True)
    receipt = saved.get_json()
    assert receipt["result"] == "committed"
    with database(client) as conn:
        identity = conn.execute(
            "SELECT ref FROM WorkbenchEntityRefs WHERE kind='operator_calendar' AND entity_key=? AND active=1",
            (entity_key(operator_code, day),)).fetchone()
    assert identity is not None and receipt["data"]["calendar_ref"] == identity["ref"]
    row = stored(client, operator_code, day)
    assert row is not None and decode_periods(row["periods_json"]) == WORK["periods"]
    shown = next(item for item in month(client, ref)["days"] if item["date"] == day)
    assert shown["calendar_ref"] == identity["ref"] and shown["explicit"]


def test_operator_calendar_with_internal_whitespace_does_not_touch_sibling(client):
    day = "2026-10-16"
    with database(client) as conn:
        conn.executemany(
            "INSERT INTO Operators(operator_id,name,status) VALUES (?,?,'active')",
            [("OP1", "正常工号"), ("OP 1", "内部空格工号")],
        )
        conn.commit()
    normal_ref = ref_of(client, "OP1")
    spaced_ref = ref_of(client, "OP 1")

    normal_token = month(client, normal_ref)["write_context"]["write_token"]
    normal_saved = command(
        client, normal_ref, "upsert",
        {"date": day, "fields": {**WORK, "periods": [{"start": "08:00", "end": "16:00", "day_offset": 0}], "note": "OP1原记录"}},
        normal_token, key="operator-calendar-trimmed-001",
    )
    assert normal_saved.status_code == 200 and normal_saved.get_json()["result"] == "committed"

    spaced_token = month(client, spaced_ref)["write_context"]["write_token"]
    spaced_saved = command(
        client, spaced_ref, "upsert",
        {"date": day, "fields": WORK},
        spaced_token, key="operator-calendar-spaced-001",
    )
    assert spaced_saved.status_code == 200 and spaced_saved.get_json()["result"] == "committed"
    spaced_row = stored(client, "OP 1", day)
    normal_row = stored(client, "OP1", day)
    assert spaced_row is not None and spaced_row["remark"] == "早班"
    assert normal_row is not None and normal_row["remark"] == "OP1原记录"

    spaced_after = month(client, spaced_ref)
    spaced_updated = command(
        client, spaced_ref, "upsert",
        {"date": day, "fields": {**WORK, "note": "更新内部空格工号"}},
        spaced_after["write_context"]["write_token"], key="operator-calendar-spaced-002",
    )
    assert spaced_updated.status_code == 200 and spaced_updated.get_json()["result"] == "committed"
    spaced_row = stored(client, "OP 1", day)
    normal_row = stored(client, "OP1", day)
    assert spaced_row is not None and spaced_row["remark"] == "更新内部空格工号"
    assert normal_row is not None and normal_row["remark"] == "OP1原记录"

    spaced_after_update = month(client, spaced_ref)
    spaced_deleted = command(
        client, spaced_ref, "delete",
        {"date": day},
        spaced_after_update["write_context"]["write_token"], key="operator-calendar-spaced-003",
    )
    assert spaced_deleted.status_code == 200 and spaced_deleted.get_json()["result"] == "committed"
    normal_row = stored(client, "OP1", day)
    assert stored(client, "OP 1", day) is None
    assert normal_row is not None and normal_row["remark"] == "OP1原记录"


@pytest.mark.parametrize(("year", "number"), [("0", "1"), ("10000", "1"), ("2026", "0"), ("2026", "13"), ("2026", "1.5")])
def test_month_reads_admit_year_and_month_only_at_route_boundary(client, monkeypatch, year, number):
    """全局与个人日历的年月只在月读路由边界准入一次：不合法的年月进服务之前就拒绝，服务层不再重验。"""
    from core.services.workbench.resource.calendars import WorkbenchCalendarService
    from core.services.workbench.resource.operator_calendars import WorkbenchOperatorCalendarService

    for service in (WorkbenchCalendarService, WorkbenchOperatorCalendarService):
        monkeypatch.setattr(service, "month", lambda *args, **kwargs: pytest.fail("不合法的年月不该进到服务层"))
    ref = ref_of(client, "OP001")
    for url in ("/api/workbench/v1/calendar/month", BASE + ref + "/calendar/month"):
        response = client.get(url, query_string={"year": year, "month": number})
        error = response.get_json()["error"]
        assert response.status_code == 400 and error["code"] == "invalid_input", url
        assert error["message"] == "请填写有效的年份和 1 至 12 的月份，当前月份没有变化。", url


def test_month_reads_share_year_month_rule_but_keep_each_calendar_wording(client):
    """两个月读入口共用同一条年月准入；查询参数重复或多余时，仍各自说明是哪本日历的查询条件。"""
    ref = ref_of(client, "OP001")
    for url, calendar in (("/api/workbench/v1/calendar/month", "工作日历"), (BASE + ref + "/calendar/month", "个人日历")):
        for query in ("?year=2026&year=2027&month=10", "?year=2026&month=10&page=1"):
            error = client.get(url + query).get_json()["error"]
            assert error["code"] == "invalid_input"
            assert error["message"] == calendar + "的查询条件有重复或不支持的项，当前月份没有变化。请刷新页面后重新选择月份。", url + query


def test_range_normalizes_input_once_per_boundary_and_confirms_preview_token(client, monkeypatch):
    """范围预检与确认各在路由边界归一一次；写锁内按同一份已归一的范围操作重算逐日结果并核对预检签发的令牌。"""
    from core.services.workbench.resource import operator_calendars

    ref = ref_of(client, "OP001")
    save_day(client, ref, DAY, WORK, "operator-calendar-request-00001")
    normalized = []
    real = operator_calendars.normalize_operator_calendar_input
    monkeypatch.setattr(operator_calendars, "normalize_operator_calendar_input",
                        lambda action, payload: normalized.append(action) or real(action, payload))
    data = range_preview(client, ref, CLEAR)
    assert data["range"] == CLEAR and data["counts"] == {"selected": 1, "changed": 1} and normalized == ["range"]
    assert data["write_context"]["capabilities"] == {"operator.calendar_range": True}
    cleared = range_confirm(client, ref, data)
    assert cleared.status_code == 200, cleared.get_data(as_text=True)
    receipt = cleared.get_json()
    assert receipt["result"] == "committed" and [item["result"] for item in receipt["data"]["dates"]] == ["committed"]
    assert normalized == ["range", "range"]
    assert stored(client, "OP001", DAY) is None


def test_range_set_expands_every_selected_date_including_days_without_personal_rows(client):
    """设置按「应用到」逐日展开整段范围，没有个人行的日期一起新增；许可按显式给出的写，未要求替换的备注逐日保留。"""
    ref = ref_of(client, "OP001")
    # 10-04 原来单独设成休息（普通件、急件都不可排）并带备注；改成上班后两项许可按这次给的写，不沿用原来的「不可以」。
    save_day(client, ref, "2026-10-04", {"type": "rest", "allowNormal": "no", "allowUrgent": "no", "periods": [], "note": "原备注"},
             "operator-calendar-set-00001")
    data = range_preview(client, ref, {**SPAN, "scope": "weekend", "operation": "upsert", "fields": SET_WORK})
    assert data["counts"] == {"selected": 2, "changed": 2}
    assert [(day["date"], day["result"]) for day in data["days"]] == [("2026-10-03", "new"), ("2026-10-04", "update")]
    first, second = data["days"]
    assert first["before"]["explicit"] is False and second["before"]["allow_normal"] == "no"
    for day in data["days"]:
        after = day["after"]
        assert after["explicit"] is True and after["day_type"] == "workday" and after["periods"] == SET_WORK["periods"]
        assert (after["allow_normal"], after["allow_urgent"], after["efficiency"]) == ("yes", "yes", 1.0)
    assert (first["after"]["remark"], second["after"]["remark"]) == (None, "原备注")
    confirmed = range_confirm(client, ref, data, key="operator-calendar-set-00002")
    assert confirmed.status_code == 200, confirmed.get_data(as_text=True)
    receipt = confirmed.get_json()
    assert receipt["result"] == "committed"
    assert [(item["date"], item["result"]) for item in receipt["data"]["dates"]] == [
        ("2026-10-03", "committed"), ("2026-10-04", "committed")]
    for day, remark in (("2026-10-03", None), ("2026-10-04", "原备注")):
        row = stored(client, "OP001", day)
        assert row is not None and row["day_type"] == "workday" and row["remark"] == remark
        assert (row["allow_normal"], row["allow_urgent"]) == ("yes", "yes")
        assert decode_periods(row["periods_json"]) == SET_WORK["periods"]
    assert [day for day in ("2026-10-01", "2026-10-02", "2026-10-05") if stored(client, "OP001", day)] == []
    shown = {day["date"]: day for day in month(client, ref)["days"]}
    assert shown["2026-10-03"]["calendar_ref"] == receipt["data"]["dates"][0]["calendar_ref"]
    # 同一安排再预检：两天都已是这样设置，没有要改动的日期。
    again = range_preview(client, ref, {**SPAN, "scope": "weekend", "operation": "upsert", "fields": SET_WORK})
    assert again["counts"] == {"selected": 2, "changed": 0}
    assert [day["result"] for day in again["days"]] == ["unchanged", "unchanged"]


def test_range_set_replaces_notes_only_when_asked(client):
    ref = ref_of(client, "OP001")
    save_day(client, ref, "2026-10-05", {**WORK, "note": "甲"}, "operator-calendar-note-00001")
    save_day(client, ref, "2026-10-06", {**WORK, "note": "乙"}, "operator-calendar-note-00002")
    span = {"start_date": "2026-10-05", "end_date": "2026-10-06", "scope": "all", "operation": "upsert"}
    kept = range_preview(client, ref, {**span, "fields": SET_WORK})
    assert range_confirm(client, ref, kept, key="operator-calendar-note-00003").status_code == 200
    assert [stored(client, "OP001", day)["remark"] for day in ("2026-10-05", "2026-10-06")] == ["甲", "乙"]
    for note, key in (("统一", "operator-calendar-note-00004"), (None, "operator-calendar-note-00005")):
        replaced = range_preview(client, ref, {**span, "fields": {**SET_WORK, "note": note}})
        assert range_confirm(client, ref, replaced, key=key).status_code == 200
        assert [stored(client, "OP001", day)["remark"] for day in ("2026-10-05", "2026-10-06")] == [note, note]


def test_range_clear_deletes_only_existing_rows_on_selected_dates(client):
    ref = ref_of(client, "OP001")
    save_day(client, ref, "2026-10-03", WORK, "operator-calendar-clear-00001")
    save_day(client, ref, "2026-10-05", WORK, "operator-calendar-clear-00002")
    data = range_preview(client, ref, {**CLEAR, "scope": "weekday"})
    assert data["counts"] == {"selected": 1, "changed": 1}
    assert [(day["date"], day["result"], day["after"]) for day in data["days"]] == [("2026-10-05", "delete", None)]
    assert data["days"][0]["before"]["explicit"] is True
    assert range_confirm(client, ref, data, key="operator-calendar-clear-00003").status_code == 200
    assert stored(client, "OP001", "2026-10-05") is None and stored(client, "OP001", "2026-10-03") is not None
    empty = range_preview(client, ref, {**CLEAR, "scope": "weekday"})
    assert empty["counts"] == {"selected": 0, "changed": 0} and empty["days"] == []


@pytest.mark.parametrize(("payload", "path"), [
    ({**SPAN, "scope": "all", "operation": "upsert", "fields": {k: v for k, v in SET_WORK.items() if k != "allowUrgent"}},
     "fields.allowUrgent"),
    ({**SPAN, "scope": "all", "operation": "upsert", "fields": {k: v for k, v in SET_WORK.items() if k != "allowNormal"}},
     "fields.allowNormal"),
    ({**SPAN, "scope": "all", "operation": "upsert", "fields": {k: v for k, v in SET_WORK.items() if k != "periods"}},
     "fields.periods"),
    ({**SPAN, "scope": "all", "operation": "upsert", "fields": {"eff": 100}}, "fields.type"),
    ({**SPAN, "scope": "all", "operation": "upsert"}, "fields.type"),
    ({**SPAN, "scope": "all", "operation": "delete", "fields": {}}, "fields"),
    ({**SPAN, "scope": "workday", "operation": "delete"}, "scope"),
    ({**SPAN, "operation": "delete"}, "scope"),
    ({**SPAN, "scope": "all"}, "operation"),
    ({"start_date": "2026-01-01", "end_date": "2029-01-01", "scope": "all", "operation": "delete"}, "end_date"),
])
def test_range_input_rejects_incomplete_or_unknown_choices(client, payload, path):
    """设为上班必须给工作时段和两项许可；「应用到」「维护方式」都要显式选；范围最多 1096 天。"""
    response = client.post(BASE + ref_of(client, "OP001") + "/calendar/range-preview", json={"input": payload})
    assert response.status_code == 422, response.get_data(as_text=True)
    assert [field["path"] for field in response.get_json()["error"]["fields"]] == [path]


def test_range_set_accepts_explicit_zero_hours_and_replays_idempotently(client):
    """范围设为上班时，显式空时段（零工时）与禁排许可均可保存，且同 request_key 重放直接回原回执。"""
    ref = ref_of(client, "OP001")
    zero_work = {"type": "work", "periods": [], "eff": 100, "allowNormal": "no", "allowUrgent": "no"}
    data = range_preview(client, ref, {**SPAN, "scope": "weekend", "operation": "upsert", "fields": zero_work})
    assert data["counts"] == {"selected": 2, "changed": 2}
    assert all(day["after"]["periods"] == [] and day["after"]["allow_normal"] == "no"
               and day["after"]["allow_urgent"] == "no" for day in data["days"])
    first = range_confirm(client, ref, data, key="operator-calendar-zero-00001")
    assert first.status_code == 200, first.get_data(as_text=True)
    first_body = first.get_json()
    replay = range_confirm(client, ref, data, key="operator-calendar-zero-00001")
    assert replay.status_code == 200
    replay_body = replay.get_json()
    assert replay_body["replayed"] is True and first_body["replayed"] is False
    assert replay_body["receipt_ref"] == first_body["receipt_ref"] and replay_body["data"] == first_body["data"]
    for day in ("2026-10-03", "2026-10-04"):
        row = stored(client, "OP001", day)
        assert row is not None and row["day_type"] == "workday" and row["periods_json"] == "[]"
        assert (row["allow_normal"], row["allow_urgent"]) == ("no", "no")


def test_range_ticket_binds_operation_day_states_and_holiday_default_efficiency(client):
    """范围票绑定人员、这次操作（含筛选与字段）、命中日期的原状态与逐日结果；预检用到的假期默认效率或人员状态变了也作废。"""
    from data.repositories.config_repo import ConfigRepository

    ref = ref_of(client, "OP001")
    rest = {**SPAN, "scope": "all", "operation": "upsert", "fields": {"type": "rest"}}
    stale_day = range_preview(client, ref, rest)
    save_day(client, ref, "2026-10-02", WORK, "operator-calendar-ticket-00001")
    rejected = range_confirm(client, ref, stale_day, key="operator-calendar-ticket-00002")
    assert rejected.status_code == 409 and rejected.get_json()["error"]["code"] == "stale_write"

    other_input = range_preview(client, ref, rest)
    rejected = range_confirm(client, ref, other_input, key="operator-calendar-ticket-00003",
                             payload={**other_input["range"], "scope": "weekend"})
    assert rejected.status_code == 409 and rejected.get_json()["error"]["code"] == "stale_write"

    stale_default = range_preview(client, ref, rest)
    with database(client) as conn:
        ConfigRepository(conn).set_batch([("holiday_default_efficiency", "0.5", None)])
        conn.commit()
    rejected = range_confirm(client, ref, stale_default, key="operator-calendar-ticket-00004")
    assert rejected.status_code == 409 and rejected.get_json()["error"]["code"] == "stale_write"
    assert stored(client, "OP001", "2026-10-01") is None

    stale_operator = range_preview(client, ref, rest)
    with database(client) as conn:
        conn.execute("UPDATE Operators SET name='张三更新' WHERE operator_id='OP001'")
        conn.commit()
    rejected = range_confirm(client, ref, stale_operator, key="operator-calendar-ticket-00005")
    assert rejected.status_code == 409 and rejected.get_json()["error"]["code"] == "stale_write"
    assert stored(client, "OP001", "2026-10-01") is None

    fresh = range_preview(client, ref, rest)
    assert range_confirm(client, ref, fresh, key="operator-calendar-ticket-00006").status_code == 200
    assert stored(client, "OP001", "2026-10-01")["efficiency"] == 0.5
    assert stored(client, "OP001", "2026-10-02")["efficiency"] == 0.9


def test_write_guards_confirm_tokens_against_original_calendar_facts_without_rebuilding_display(client, monkeypatch):
    """单日写保护与范围确认按原始日历事实核对月读、范围预检签发的写令牌，核对时不再排月历、解码时段；事实变了照样判过期。"""
    from core.services.workbench.resource.operator_calendars import WorkbenchOperatorCalendarService

    ref = ref_of(client, "OP001")
    assert command(client, ref, "upsert", {"date": DAY, "fields": WORK},
                   month(client, ref)["write_context"]["write_token"]).status_code == 200
    month_token = month(client, ref)["write_context"]["write_token"]
    preview = range_preview(client, ref, CLEAR)
    for name in ("month", "preview_range", "_listed_state"):
        monkeypatch.setattr(WorkbenchOperatorCalendarService, name,
                            lambda *args, **kwargs: pytest.fail("写保护不该为核对写令牌重建展示"))
    later = "2026-10-20"
    saved = command(client, ref, "upsert", {"date": later, "fields": WORK}, month_token, key="operator-calendar-guard-0001")
    assert saved.status_code == 200 and saved.get_json()["result"] == "committed"
    stale = command(client, ref, "delete", {"date": later}, month_token, key="operator-calendar-guard-0002")
    assert stale.status_code == 409 and stale.get_json()["error"]["code"] == "stale_write"
    # 范围令牌只绑范围内命中的天，范围外那天的保存不让它过期。
    cleared = range_confirm(client, ref, preview, key="operator-calendar-guard-0003")
    assert cleared.status_code == 200, cleared.get_data(as_text=True)
    assert [item["date"] for item in cleared.get_json()["data"]["dates"]] == [DAY]
    assert stored(client, "OP001", DAY) is None and stored(client, "OP001", later) is not None


def test_write_tokens_bind_the_original_facts_of_the_shown_days(client, monkeypatch):
    """月读与单日写保护、范围预检与确认各从同一份原始日历事实算写令牌：每天的个人行、永久编号与历史（不再重复挂顶层 revision），
    月度写票另绑默认工作时段修订号；单日清除零引擎构造与解码，提交已规范化时段不二次 normalize 或往返 decode。"""
    from datetime import datetime

    from core.infrastructure.transaction import TransactionManager
    from core.models import calendar_periods as periods_mod
    from core.models import workbench_calendar as wb_cal_mod
    from core.services.workbench.resource.operator_calendars import WorkbenchOperatorCalendarService

    ref = ref_of(client, "OP001")
    norm_calls, decode_calls = [], []
    orig_admit, orig_decode = wb_cal_mod.admit_periods, periods_mod.decode_periods_with_bounds
    monkeypatch.setattr(wb_cal_mod, "admit_periods", lambda val: norm_calls.append(val) or orig_admit(val))
    monkeypatch.setattr(periods_mod, "decode_periods_with_bounds", lambda raw: decode_calls.append(raw) or orig_decode(raw))

    token = month(client, ref)["write_context"]["write_token"]
    norm_calls.clear()
    decode_calls.clear()
    assert command(client, ref, "upsert", {"date": DAY, "fields": WORK}, token, key="operator-calendar-facts-0001").status_code == 200
    assert len(norm_calls) == 1
    assert decode_calls == []

    assert command(client, ref, "upsert", {"date": "2026-10-06", "fields": WORK},
                   month(client, ref)["write_context"]["write_token"], key="operator-calendar-facts-0002").status_code == 200
    delete_token = month(client, ref)["write_context"]["write_token"]
    with monkeypatch.context() as no_engine:
        no_engine.setattr(WorkbenchOperatorCalendarService, "_base_engine",
                          lambda *args, **kwargs: pytest.fail("单日清除不该构造日历引擎或解码默认时段"))
        no_engine.setattr(periods_mod, "decode_periods_with_bounds",
                          lambda *args, **kwargs: pytest.fail("单日清除不该解码时段"))
        cleared = command(client, ref, "delete", {"date": "2026-10-06"}, delete_token, key="operator-calendar-facts-0003")
    assert cleared.status_code == 200

    # 修改默认工作时段推进 workbench_calendar_defaults 修订，旧月度写令牌失效。
    stale_default_token = month(client, ref)["write_context"]["write_token"]
    with database(client) as conn:
        conn.execute(
            "INSERT INTO WorkbenchCalendarDefaults(singleton,periods_json) VALUES (1,'[{\"start\":\"08:00\",\"end\":\"12:00\",\"day_offset\":0}]') "
            "ON CONFLICT(singleton) DO UPDATE SET periods_json=excluded.periods_json"
        )
        conn.commit()
    stale_after_default = command(client, ref, "delete", {"date": DAY}, stale_default_token, key="operator-calendar-facts-0004")
    assert stale_after_default.status_code == 409 and stale_after_default.get_json()["error"]["code"] == "stale_write"

    raw_keys = ("date", "row", "identity", "history")
    with database(client) as conn, TransactionManager(conn).transaction():
        service = WorkbenchOperatorCalendarService(conn, "OP001")
        shown = service.month(2026, 10, as_of=datetime(2026, 10, 1))
        assert all("revision" not in day for day in shown["days"])
        assert service.month_facts(2026, 10) == shown["facts"] == {
            "year": 2026, "month": 10,
            "days": [{key: day[key] for key in raw_keys} for day in shown["days"]]}
        request = WorkbenchOperatorCalendarService.normalize("range", CLEAR)
        preview = service.preview_range(request)
        assert [day["date"] for day in preview["days"]] == [DAY]
        changes, facts = service.range_plan(request)
        assert facts == preview["facts"] and [after for _before, after in changes] == [None]
        assert [{key: day[key] for key in raw_keys} for day in facts] == [
            raw for raw in shown["facts"]["days"] if raw["date"] == DAY]
        assert [day["after"] for day in facts] == [None]


def test_range_preview_read_failure_reports_nothing_committed(client):
    ref = ref_of(client, "OP001")
    deny_table_reads(client.application, "OperatorCalendar")
    response = client.post(BASE + ref + "/calendar/range-preview", json={"input": CLEAR})
    assert_read_failure(response)


def test_month_and_range_preview_avoid_resource_dependency_queries_and_prebind_stale_token(client, monkeypatch):
    from core.services.workbench.resource.operator_calendars import WorkbenchOperatorCalendarService
    from core.services.workbench.resource.table_facts import capture_change_facts

    monkeypatch.setattr(
        "core.services.workbench.resource.queries.capture_change_facts",
        lambda *args, **kwargs: (_ for _ in ()).throw(AssertionError("operator calendar should not capture resource change facts")),
    )
    ref = ref_of(client, "OP001")
    initial = client.get(BASE + ref + "/calendar/month", query_string={"year": 2026, "month": 10}).get_json()
    snapshot_ref = initial["meta"]["snapshot_ref"]
    token = initial["data"]["write_context"]["write_token"]
    assert command(client, ref, "upsert", {"date": DAY, "fields": WORK}, token).status_code == 200
    assert capture_change_facts is not None

    monkeypatch.setattr(
        WorkbenchOperatorCalendarService,
        "month",
        lambda *args, **kwargs: (_ for _ in ()).throw(AssertionError("stale month token should fail before reading month")),
    )
    stale = client.get(BASE + ref + "/calendar/month", query_string={"year": 2026, "month": 10, "snapshot_ref": snapshot_ref})
    assert stale.status_code == 409 and stale.get_json()["error"]["code"] == "snapshot_stale"


def test_selected_operator_calendar_export_admits_refs_once_and_resolves_them_per_download(client, monkeypatch):
    from core.services.workbench.resource.queries import WorkbenchResourceQueryService
    from web.routes.workbench import calendar_files

    files = "/api/workbench/v1/calendar-files/operator_calendar/"
    with database(client) as conn:
        conn.executemany(
            "INSERT INTO OperatorCalendar(operator_id,date,day_type,efficiency,allow_normal,allow_urgent,periods_json) "
            "VALUES (?,?,'workday',1,'yes','yes','[{\"start\":\"09:00\",\"end\":\"17:00\",\"day_offset\":0}]')",
            [("OP001", DAY), ("OP002", DAY)],
        )
        conn.commit()
    selected = [ref_of(client, "OP001")]

    def export_ref():
        response = client.post(files + "export-preview", json={"range": {"start_date": DAY, "end_date": DAY},
                                                              "scope": {"operator_refs": selected}})
        assert response.status_code == 200, response.get_data(as_text=True)
        data = response.get_json()["data"]
        assert data["range"]["selected_refs"] == selected
        return data["export_ref"]

    def download(ref):
        return client.get(files + "export", query_string={"export_ref": ref, "format": "csv"})

    ref, resolved, resolve_refs = export_ref(), [], WorkbenchResourceQueryService.resolve_refs
    with monkeypatch.context() as patch:
        for name in ("check_range", "resource_refs"):
            patch.setattr(calendar_files, name, lambda *args, **kwargs: pytest.fail("下载不该再准入预检已存的范围"))
        patch.setattr(WorkbenchResourceQueryService, "resolve_refs",
                      lambda self, refs: resolved.append(refs) or resolve_refs(self, refs))
        exported = download(ref)
    assert exported.status_code == 200, exported.get_data(as_text=True)
    text = exported.data.decode("utf-8-sig")
    assert "OP001" in text and "OP002" not in text
    assert resolved == [selected]
    ref = export_ref()
    with database(client) as conn:
        conn.execute("UPDATE Operators SET name='改名' WHERE operator_id='OP002'")
        conn.commit()
    stale = download(ref)
    assert stale.status_code == 409 and stale.get_json()["error"]["code"] == "snapshot_stale"
    ref = export_ref()
    with database(client) as conn:
        # 个人日历是人员删除的依赖：先清掉本人的个人日历，再删人员。
        conn.execute("DELETE FROM OperatorCalendar WHERE operator_id='OP001'")
        conn.execute("DELETE FROM Operators WHERE operator_id='OP001'")
        conn.commit()
    # 先重绑快照、后读人员行：选中的人已删除时读快照修订变化，优先报 409 snapshot_stale。
    missing = download(ref)
    assert missing.status_code == 409 and missing.get_json()["error"]["code"] == "snapshot_stale"


def test_operator_calendar_month_snapshot_ignores_other_operators_and_global_work_calendar(client):
    """R5-OD43：个人日历月读只绑定本人状态与个人日历/默认时段，无关人员或全局工作日历变化不使其 snapshot_ref 过期。"""
    ref = ref_of(client, "OP001")
    initial = client.get(BASE + ref + "/calendar/month", query_string={"year": 2026, "month": 10}).get_json()
    snapshot_ref = initial["meta"]["snapshot_ref"]

    with database(client) as conn:
        conn.execute("INSERT INTO Operators(operator_id,name,status) VALUES ('OP003','王五','active')")
        conn.execute(
            "INSERT INTO WorkCalendar(date,day_type,efficiency,allow_normal,allow_urgent,periods_json) "
            "VALUES ('2026-10-08','workday',1,'yes','yes','[{\"start\":\"08:00\",\"end\":\"16:00\",\"day_offset\":0}]')"
        )
        conn.commit()
    still_fresh = client.get(
        BASE + ref + "/calendar/month",
        query_string={"year": 2026, "month": 10, "snapshot_ref": snapshot_ref},
    )
    assert still_fresh.status_code == 200, still_fresh.get_json()

    with database(client) as conn:
        conn.execute("UPDATE Operators SET name='张三改名' WHERE operator_id='OP001'")
        conn.commit()
    stale = client.get(
        BASE + ref + "/calendar/month",
        query_string={"year": 2026, "month": 10, "snapshot_ref": snapshot_ref},
    )
    assert stale.status_code == 409 and stale.get_json()["error"]["code"] == "snapshot_stale"
