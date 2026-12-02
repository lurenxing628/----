"""个人工作日历月视图签发能力，单日保存后清除实际记录；选人导出只在预检准入一次。"""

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
    assert BASE + "<ref>/calendar/month" in rules and BASE + "<ref>/calendar/range-clear" in rules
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


def test_range_clear_normalizes_range_once_and_confirms_preview_token(client, monkeypatch):
    """范围预检与确认各在路由边界归一一次；写锁内按同一份已归一范围重算预检并核对预检签发的令牌。"""
    from core.services.workbench.resource import operator_calendars

    ref = ref_of(client, "OP001")
    token = month(client, ref)["write_context"]["write_token"]
    assert command(client, ref, "upsert", {"date": DAY, "fields": WORK}, token).status_code == 200
    normalized = []
    real = operator_calendars.normalize_operator_calendar_input
    monkeypatch.setattr(operator_calendars, "normalize_operator_calendar_input",
                        lambda action, payload: normalized.append(action) or real(action, payload))
    span = {"start_date": "2026-10-01", "end_date": "2026-10-07"}
    preview = client.post(BASE + ref + "/calendar/range-preview", json={"input": span})
    assert preview.status_code == 200, preview.get_data(as_text=True)
    data = preview.get_json()["data"]
    assert data["range"] == span and data["count"] == 1 and normalized == ["range_clear"]
    cleared = client.post(BASE + ref + "/calendar/range-clear", json={
        "request_key": "operator-calendar-range-00001", "write_token": data["write_context"]["write_token"], "input": span})
    assert cleared.status_code == 200, cleared.get_data(as_text=True)
    receipt = cleared.get_json()
    assert receipt["result"] == "committed" and receipt["data"]["cleared_count"] == 1
    assert normalized == ["range_clear", "range_clear"]
    assert stored(client, "OP001", DAY) is None


def test_write_guards_confirm_tokens_against_original_calendar_facts_without_rebuilding_display(client, monkeypatch):
    """单日写保护与范围确认按原始日历事实核对月读、范围预检签发的写令牌，核对时不再排月历、解码时段；事实变了照样判过期。"""
    from core.services.workbench.resource.operator_calendars import WorkbenchOperatorCalendarService

    ref = ref_of(client, "OP001")
    assert command(client, ref, "upsert", {"date": DAY, "fields": WORK},
                   month(client, ref)["write_context"]["write_token"]).status_code == 200
    month_token = month(client, ref)["write_context"]["write_token"]
    span = {"start_date": "2026-10-01", "end_date": "2026-10-07"}
    range_token = client.post(BASE + ref + "/calendar/range-preview", json={"input": span}).get_json()[
        "data"]["write_context"]["write_token"]
    for name in ("month", "preview_range_clear", "_listed_state"):
        monkeypatch.setattr(WorkbenchOperatorCalendarService, name,
                            lambda *args, **kwargs: pytest.fail("写保护不该为核对写令牌重建展示"))
    later = "2026-10-20"
    saved = command(client, ref, "upsert", {"date": later, "fields": WORK}, month_token, key="operator-calendar-guard-0001")
    assert saved.status_code == 200 and saved.get_json()["result"] == "committed"
    stale = command(client, ref, "delete", {"date": later}, month_token, key="operator-calendar-guard-0002")
    assert stale.status_code == 409 and stale.get_json()["error"]["code"] == "stale_write"
    # 范围令牌只绑范围内单独设过的天，范围外那天的保存不让它过期。
    cleared = client.post(BASE + ref + "/calendar/range-clear", json={
        "request_key": "operator-calendar-guard-0003", "write_token": range_token, "input": span})
    assert cleared.status_code == 200, cleared.get_data(as_text=True)
    assert cleared.get_json()["data"]["cleared_count"] == 1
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
    span = {"start_date": "2026-10-01", "end_date": "2026-10-07"}
    with database(client) as conn, TransactionManager(conn).transaction():
        service = WorkbenchOperatorCalendarService(conn, "OP001")
        shown = service.month(2026, 10, as_of=datetime(2026, 10, 1))
        assert all("revision" not in day for day in shown["days"])
        assert service.month_facts(2026, 10) == shown["facts"] == {
            "year": 2026, "month": 10,
            "days": [{key: day[key] for key in raw_keys} for day in shown["days"]]}
        preview = service.preview_range_clear(span)
        assert [day["date"] for day in preview["days"]] == [DAY]
        assert service.range_facts(span) == preview["facts"] == {
            "request": span, "days": [{key: day[key] for key in raw_keys} for day in preview["days"]]}


def test_range_preview_read_failure_reports_nothing_committed(client):
    ref = ref_of(client, "OP001")
    deny_table_reads(client.application, "OperatorCalendar")
    response = client.post(BASE + ref + "/calendar/range-preview",
                           json={"input": {"start_date": "2026-10-01", "end_date": "2026-10-07"}})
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
